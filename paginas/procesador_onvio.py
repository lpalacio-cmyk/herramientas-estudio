"""
Procesador Asientos ONVIO — versión web
---------------------------------------
Conversión del script transformador_onvio.py a Streamlit.
Mantiene la lógica original (melt + validación de partida doble) y ofrece
dos formas de cargar datos:
  1. Pegar el bloque copiado desde Excel (encabezado + filas).
  2. Subir un archivo Excel.

Las columnas de meses se leen de los propios encabezados pegados/subidos, no
hay configuración de período aparte. Los montos aceptan formato argentino
(487.000,66), anglo (487000.66), contable con paréntesis para negativos
(con o sin símbolo de moneda).
"""

import io
from calendar import monthrange
from datetime import date, datetime

import pandas as pd
import streamlit as st


# ============================================================
#  Lógica de negocio
# ============================================================

NOMBRE_BASE_SALIDA = "Asientos_ONVIO"


def parsear_monto(valor) -> float:
    """
    Convierte cualquier formato de número a float.
    Acepta:
      - Argentino: 487.000,66 / -487.000,66
      - Anglo: 487000.66
      - US con miles: 487,000.66
      - Contable: (487.000,66) → negativo
      - Con moneda: $ 487.000,66
      - Vacío / None / NaN → 0.0
    """
    if pd.isna(valor) or valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)

    s = str(valor).strip()
    if not s or s.lower() in ("nan", "none", "-"):
        return 0.0

    # Paréntesis = negativo (formato contable)
    negativo = False
    if s.startswith("(") and s.endswith(")"):
        negativo = True
        s = s[1:-1].strip()

    # Quitar símbolos de moneda y espacios (incl. no-break space)
    for c in ("$", "ARS", "USD", "€", " ", "\u00a0", "'"):
        s = s.replace(c, "")

    # Determinar separador decimal por posición del último signo
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # AR: 487.000,66 → coma es decimal
            s = s.replace(".", "").replace(",", ".")
        else:
            # US: 487,000.66 → coma es miles
            s = s.replace(",", "")
    elif "," in s:
        # Solo coma → asumimos decimal (formato AR)
        s = s.replace(",", ".")
    # Solo punto → ya está en formato anglo, lo dejamos

    try:
        n = float(s)
        return -n if negativo else n
    except ValueError:
        return 0.0


def transformar(df_entrada: pd.DataFrame) -> tuple[pd.DataFrame | None, str]:
    """
    Toma el DataFrame con Código, Concepto y columnas de meses, y devuelve
    (df_resultado, mensaje). Si no balancea, devuelve (None, mensaje_de_error).
    """
    df = df_entrada.copy()

    if "Código" not in df.columns or "Concepto" not in df.columns:
        return None, "Faltan las columnas 'Código' y/o 'Concepto'."

    # Eliminar filas sin código (filas vacías que vienen de la grilla)
    df = df[df["Código"].notna() & (df["Código"].astype(str).str.strip() != "")].copy()

    if df.empty:
        return None, "No hay filas con datos para procesar."

    df["Orden_Original"] = df.index

    cols_fijas = ["Código", "Concepto", "Orden_Original"]
    cols_meses = [c for c in df.columns if c not in cols_fijas]

    if not cols_meses:
        return None, "No se encontraron columnas de meses para procesar."

    # Aplicar parser robusto a las columnas de meses (acepta cualquier formato)
    for col in cols_meses:
        df[col] = df[col].apply(parsear_monto)

    # Melt (desdinamizar)
    df_melted = df.melt(
        id_vars=cols_fijas,
        value_vars=cols_meses,
        var_name="Fecha_Cabecera",
        value_name="Monto",
    )

    df_melted = df_melted[df_melted["Monto"] != 0].copy()

    if df_melted.empty:
        return None, "Todas las celdas están en cero. No hay nada para importar."

    # Formato de fecha
    df_melted["Fecha_Cabecera"] = pd.to_datetime(
        df_melted["Fecha_Cabecera"], errors="coerce", dayfirst=True
    )

    if df_melted["Fecha_Cabecera"].isna().any():
        return None, "Hay encabezados de meses que no se pudieron interpretar como fecha."

    # Ordenar por fecha y orden original
    df_melted.sort_values(
        by=["Fecha_Cabecera", "Orden_Original"],
        ascending=[True, True],
        inplace=True,
    )

    # Numeración
    df_melted["Nro. Asiento"] = df_melted.groupby("Fecha_Cabecera").ngroup() + 1
    df_melted["Fecha Imputacion"] = df_melted["Fecha_Cabecera"].apply(
        lambda f: f + pd.offsets.MonthEnd(0)
    )
    df_melted["Nro. Pase"] = df_melted.groupby("Nro. Asiento").cumcount() + 1

    # Selección y renombre final
    df_final = df_melted[
        ["Nro. Asiento", "Nro. Pase", "Fecha Imputacion", "Código", "Concepto", "Monto"]
    ].copy()
    df_final.columns = [
        "Nro. Asiento",
        "Nro. Pase",
        "Fecha Imputacion",
        "Código de Cuenta",
        "Concepto/Descripción",
        "Monto",
    ]
    df_final["Fecha Imputacion"] = df_final["Fecha Imputacion"].dt.strftime("%d/%m/%Y")

    # Validación de partida doble (por asiento)
    sumas_por_asiento = df_final.groupby("Nro. Asiento")["Monto"].sum().round(2)
    desbalanceados = sumas_por_asiento[sumas_por_asiento != 0]

    if not desbalanceados.empty:
        detalle = ", ".join(
            f"Asiento #{n}: {v:,.2f}" for n, v in desbalanceados.items()
        )
        return None, (
            f"⚖️ Hay asientos que no balancean. Revisá los totales por mes en tu Excel.\n\n"
            f"Diferencias detectadas — {detalle}"
        )

    return df_final, "OK"


def df_a_excel_bytes(df: pd.DataFrame) -> bytes:
    """Convierte el DataFrame final a un Excel en memoria."""
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Asientos")
    buffer.seek(0)
    return buffer.getvalue()


def generar_modelo_excel(anio: int) -> bytes:
    """Modelo Excel con Código, Concepto y 12 columnas (fin de mes del año
    dado), más dos filas de ejemplo balanceadas entre sí. El usuario ajusta
    las fechas o borra columnas según su período."""
    cols_meses = [
        date(anio, m, monthrange(anio, m)[1]).strftime("%d/%m/%Y")
        for m in range(1, 13)
    ]
    monto_ejemplo = 100000
    fila1 = {"Código": "1.1.03.02.02",
             "Concepto": "Deudores Varios (EJEMPLO - reemplazá esta fila)"}
    fila2 = {"Código": "4.1.01.03.04",
             "Concepto": "Ventas (EJEMPLO - reemplazá esta fila)"}
    for c in cols_meses:
        fila1[c] = monto_ejemplo
        fila2[c] = -monto_ejemplo
    df = pd.DataFrame([fila1, fila2])
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Hoja1")
    buffer.seek(0)
    return buffer.getvalue()


# ============================================================
#  Interfaz de usuario
# ============================================================

st.title("📒 Procesador Asientos ONVIO")
st.markdown(
    "Transformá el modelo de asiento del papel de trabajo (Código, Concepto, "
    "columnas por mes) al formato de filas que pide ONVIO para importar. "
    "Incluye validación automática de partida doble por asiento."
)

with st.expander("¿Cómo lo uso?"):
    st.markdown(
        """
        Dos formas, elegí la que te resulte más cómoda:

        **📋 Pegar desde Excel** (más rápido, sin archivos)
        1. En tu papel de trabajo en Excel, seleccioná el bloque completo
           (encabezado + filas).
        2. Copialo con `Ctrl+C`.
        3. Pegalo en el cuadro de texto y apretá Procesar.

        **📁 Subir archivo Excel** (cuando ya tenés el papel guardado como archivo)
        1. Subí el Excel del papel de trabajo.
        2. Indicá el nombre de la hoja si no es `Hoja1`.
        3. Apretá Procesar.

        En ambos casos las columnas de meses son las que vengan en tu papel
        — no hay que configurar período ni meses por separado. Soporta
        cualquier combinación: año calendario completo, ejercicios fiscales
        cross-year o meses sueltos.

        Si algún asiento no balancea, la herramienta avisa y **no genera el
        archivo**.

        💡 Los montos aceptan formato argentino (`487.000,66`), anglo
        (`487000.66`) o contable con paréntesis (`(487.000,66)`).
        """
    )

# --- Carga de datos ---
st.subheader("1. Cargar el asiento")

tab_grilla, tab_excel = st.tabs(["📋 Pegar desde Excel", "📁 Subir archivo Excel"])

df_resultado = None
mensaje = None

# ----- TAB 1: PEGAR DESDE EXCEL -----
with tab_grilla:
    st.markdown(
        "Pegá acá el bloque completo desde tu papel de trabajo en Excel: "
        "la fila de encabezado (Código, Concepto, y las fechas de cada mes) "
        "más las filas con los datos."
    )
    st.caption(
        "En Excel: seleccioná el bloque (`Ctrl+Shift+Fin` desde la celda "
        "'Código'), copiá con `Ctrl+C`, y pegá acá abajo con `Ctrl+V`."
    )

    texto_pegado = st.text_area(
        "Contenido pegado",
        height=300,
        placeholder=(
            "Código\tConcepto\t31/01/2025\t28/02/2025\t31/03/2025\n"
            "1.1.03.02.02\tDeudores Varios\t487000.66\t500150.08\t499002.87\n"
            "4.1.01.03.04\tVentas\t-487000.66\t-500150.08\t-499002.87"
        ),
        key="texto_pegado_onvio",
    )

    if st.button("Procesar contenido pegado", type="primary", key="btn_pegado"):
        if not texto_pegado.strip():
            mensaje = "Pegá primero el contenido desde Excel."
        else:
            try:
                df_pegado = pd.read_csv(
                    io.StringIO(texto_pegado),
                    sep="\t",
                    dtype=str,
                    skip_blank_lines=True,
                )
                df_pegado.columns = [str(c).strip() for c in df_pegado.columns]
                if "Código" in df_pegado.columns:
                    df_pegado["Código"] = df_pegado["Código"].astype(str).str.strip()
                with st.spinner("Procesando..."):
                    df_resultado, mensaje = transformar(df_pegado)
            except Exception as e:
                mensaje = f"No pude interpretar el contenido pegado: {e}"

# ----- TAB 2: SUBIR EXCEL -----
with tab_excel:
    st.markdown(
        "Subí el Excel del papel de trabajo (mismo formato que usabas con el "
        "`.bat`). Tiene que tener una hoja con las columnas Código, Concepto "
        "y una columna por mes."
    )

    anio_modelo = datetime.now().year
    st.download_button(
        label="⬇️ Descargar modelo Excel",
        data=generar_modelo_excel(anio_modelo),
        file_name=f"Modelo_asiento_ONVIO_{anio_modelo}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        help="Plantilla con Código, Concepto y 12 columnas (fin de mes del año actual) y dos filas de ejemplo balanceadas. Ajustá fechas y agregá/borrá columnas según tu período.",
        key="btn_descargar_modelo",
    )

    archivo = st.file_uploader(
        "Excel del asiento",
        type=["xlsx", "xls"],
        key="archivo_onvio",
    )

    nombre_hoja = st.text_input(
        "Nombre de la hoja",
        value="Hoja1",
        help="Nombre de la pestaña dentro del Excel donde están los datos.",
    )

    if st.button("Procesar (Excel)", type="primary", disabled=not archivo, key="btn_excel"):
        try:
            df_subido = pd.read_excel(archivo, sheet_name=nombre_hoja)
            df_subido.columns = [
                c.strftime("%d/%m/%Y") if isinstance(c, (datetime, pd.Timestamp)) else c
                for c in df_subido.columns
            ]
            # Preservar códigos exactos (1.1.03.02.02, 1.1.3/01/01, etc.)
            if "Código" in df_subido.columns:
                df_subido["Código"] = df_subido["Código"].astype(str).str.strip()
            with st.spinner("Procesando..."):
                df_resultado, mensaje = transformar(df_subido)
        except Exception as e:
            mensaje = f"Error al leer el Excel: {e}"

# ============================================================
#  Resultado
# ============================================================

if mensaje is not None:
    st.divider()
    st.subheader("2. Resultado")

    if df_resultado is not None:
        st.success(f"✅ Asiento balanceado correctamente. {len(df_resultado)} líneas generadas.")

        col1, col2, col3 = st.columns(3)
        col1.metric("Líneas totales", len(df_resultado))
        col2.metric("Asientos", df_resultado["Nro. Asiento"].nunique())
        col3.metric("Suma de montos", f"{df_resultado['Monto'].sum():,.2f}")

        with st.expander("Vista previa", expanded=True):
            st.dataframe(df_resultado, use_container_width=True, hide_index=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        nombre_archivo = f"{NOMBRE_BASE_SALIDA}_{timestamp}.xlsx"
        st.download_button(
            label=f"⬇️ Descargar {nombre_archivo}",
            data=df_a_excel_bytes(df_resultado),
            file_name=nombre_archivo,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
        )
    else:
        st.error(mensaje)
