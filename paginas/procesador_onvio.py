"""
Procesador Asientos ONVIO — versión web
---------------------------------------
Convierte el modelo de asiento del papel de trabajo (Código, Concepto y una
columna por mes) al formato de filas que importa ONVIO, con validación de
partida doble.

v2 (jul-2026) — soporte de columnas repetidas
  * La lectura del encabezado pasó a ser POSICIONAL. Antes, pandas renombraba
    la segunda columna con la misma fecha ("30/11/2025" → "30/11/2025.1") y esa
    cadena no se podía interpretar como fecha → "Hay encabezados de meses que
    no se pudieron interpretar como fecha". Ahora el encabezado se lee como
    fila cruda (csv.reader / header=None) y cada columna conserva su lugar.
  * Regla de armado: UN ASIENTO POR COLUMNA (igual que el script .bat original).
    Dos columnas con la misma fecha = dos asientos distintos, misma fecha de
    imputación. Con encabezados únicos el resultado es idéntico al anterior.
  * Opción para agrupar en un solo asiento las columnas del mismo mes.
  * Errores con detalle: qué asiento, qué fecha, qué columna y cuánto difiere.
  * Encabezados aceptados: fecha real de Excel, dd/mm/aaaa, aaaa-mm-dd,
    dd-mm-aa y "nov-25" / "noviembre 2025".
"""

import csv
import io
import re
import unicodedata
from calendar import monthrange
from datetime import date, datetime

import pandas as pd
import streamlit as st


# ============================================================
#  Lógica de negocio
# ============================================================

NOMBRE_BASE_SALIDA = "Asientos_ONVIO"
COL_CODIGO = "Código"
COL_CONCEPTO = "Concepto"
PREFIJO_MES = "__mes_"

MESES_ES = {
    "ene": 1, "enero": 1,
    "feb": 2, "febrero": 2,
    "mar": 3, "marzo": 3,
    "abr": 4, "abril": 4,
    "may": 5, "mayo": 5,
    "jun": 6, "junio": 6,
    "jul": 7, "julio": 7,
    "ago": 8, "agosto": 8,
    "sep": 9, "set": 9, "septiembre": 9, "setiembre": 9,
    "oct": 10, "octubre": 10,
    "nov": 11, "noviembre": 11,
    "dic": 12, "diciembre": 12,
}

FORMATOS_FECHA = ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y",
                  "%Y-%m-%d", "%Y/%m/%d", "%m/%Y", "%m-%Y")


def _sin_acentos(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )


def _es_vacio(valor) -> bool:
    """True si la celda no tiene contenido útil."""
    if valor is None:
        return True
    try:
        if pd.isna(valor):
            return True
    except (TypeError, ValueError):
        pass
    return str(valor).strip() == ""


def _a_texto(valor) -> str:
    """Celda → texto limpio. Evita el '.0' de los floats enteros."""
    if _es_vacio(valor):
        return ""
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor).strip()


def _fmt_ar(numero: float) -> str:
    """1234.5 → '1.234,50'"""
    return f"{numero:,.2f}".replace(",", "\u0001").replace(".", ",").replace("\u0001", ".")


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
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        return 0.0 if pd.isna(valor) else float(valor)
    if pd.isna(valor):
        return 0.0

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

    # Signo menos al final o menos "raro" (guion largo de Excel)
    s = s.replace("\u2212", "-").replace("\u2013", "-")
    if s.endswith("-"):
        negativo = True
        s = s[:-1]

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
    elif "." in s and re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        # Solo punto en grupos de 3 → miles al estilo AR: 16.134 → 16134
        s = s.replace(".", "")
    # Cualquier otro punto → decimal anglo, lo dejamos

    try:
        n = float(s)
        return -n if negativo else n
    except ValueError:
        return 0.0


def parsear_fecha_encabezado(valor):
    """
    Interpreta el encabezado de una columna de mes.
    Devuelve pd.Timestamp o None si no es una fecha.
    """
    if _es_vacio(valor):
        return None

    # Fecha real de Excel
    if isinstance(valor, (datetime, pd.Timestamp)):
        return pd.Timestamp(valor).normalize()
    if isinstance(valor, date):
        return pd.Timestamp(valor)

    # Serial de Excel (por si la hoja viene sin formato de fecha)
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        if 20000 <= float(valor) <= 80000:
            return pd.Timestamp("1899-12-30") + pd.Timedelta(days=float(valor))
        return None

    s = _a_texto(valor)

    # Red de seguridad: sufijo ".1" que agregaba pandas en columnas repetidas
    m = re.match(r"^(.*)\.\d{1,2}$", s)
    if m and parsear_fecha_encabezado(m.group(1)) is not None:
        s = m.group(1)

    for fmt in FORMATOS_FECHA:
        try:
            return pd.Timestamp(datetime.strptime(s, fmt))
        except ValueError:
            continue

    # "nov-25", "nov 2025", "noviembre/2025"
    m = re.match(r"^([A-Za-zÁÉÍÓÚáéíóú\.]{3,12})[\s\-/\.]+(\d{2,4})$", s)
    if m:
        nombre = _sin_acentos(m.group(1)).lower().strip(".")
        if nombre in MESES_ES:
            mes = MESES_ES[nombre]
            anio = int(m.group(2))
            if anio < 100:
                anio += 2000
            return pd.Timestamp(date(anio, mes, monthrange(anio, mes)[1]))

    return None


def leer_pegado(texto: str) -> list[list]:
    """Texto pegado desde Excel (TSV) → lista de filas, sin tocar duplicados."""
    filas = list(csv.reader(io.StringIO(texto), delimiter="\t"))
    return [[celda for celda in fila] for fila in filas]


def leer_excel(archivo, hoja: str) -> list[list]:
    """Archivo Excel → lista de filas crudas (header=None: no hay renombrado)."""
    archivo.seek(0)
    df = pd.read_excel(archivo, sheet_name=hoja, header=None, dtype=object)
    return df.values.tolist()


def normalizar_bloque(filas: list[list]):
    """
    Filas crudas (la primera es el encabezado) → (df, fechas, mensaje).

    El df devuelto tiene Código, Concepto y una columna por mes nombrada
    __mes_0, __mes_1, ... en el mismo orden en que aparecen en el papel.
    `fechas` es la lista de Timestamps alineada a esas columnas, y admite
    fechas repetidas.
    """
    filas = [f for f in filas if any(not _es_vacio(c) for c in f)]
    if not filas:
        return None, [], "No hay datos para procesar."

    ancho = max(len(f) for f in filas)
    encabezado = list(filas[0]) + [None] * (ancho - len(filas[0]))
    datos = [list(f) + [None] * (ancho - len(f)) for f in filas[1:]]

    if not datos:
        return None, [], "Sólo encontré la fila de encabezado, sin filas de datos."

    # --- ubicar Código y Concepto (tolerante a mayúsculas/acentos) ---
    idx_codigo = idx_concepto = None
    for i, celda in enumerate(encabezado):
        clave = _sin_acentos(_a_texto(celda)).lower()
        if clave == "codigo" and idx_codigo is None:
            idx_codigo = i
        elif clave == "concepto" and idx_concepto is None:
            idx_concepto = i

    if idx_codigo is None or idx_concepto is None:
        return None, [], (
            "Faltan las columnas 'Código' y/o 'Concepto' en la fila de "
            "encabezado. Asegurate de incluirla al copiar el bloque."
        )

    # --- columnas de meses, por posición ---
    claves, fechas, indices, problemas = [], [], [], []
    for i, celda in enumerate(encabezado):
        if i in (idx_codigo, idx_concepto):
            continue
        columna_vacia = all(_es_vacio(f[i]) for f in datos)
        if _es_vacio(celda):
            if not columna_vacia:
                problemas.append(f"columna {i + 1} (tiene montos pero el encabezado está vacío)")
            continue
        fecha = parsear_fecha_encabezado(celda)
        if fecha is None:
            problemas.append(f"columna {i + 1}: «{_a_texto(celda)}»")
            continue
        claves.append(f"{PREFIJO_MES}{len(claves)}")
        fechas.append(fecha)
        indices.append(i)

    if problemas:
        return None, [], (
            "Hay encabezados de meses que no se pudieron interpretar como fecha:\n\n"
            + "\n".join(f"• {p}" for p in problemas)
            + "\n\nUsá el formato dd/mm/aaaa (por ejemplo 30/11/2025). "
            "Se admiten varias columnas con la misma fecha. Si alguna es una "
            "columna de control (Total, Suma, Diferencia), dejala afuera de la "
            "selección al copiar."
        )

    if not claves:
        return None, [], "No se encontraron columnas de meses para procesar."

    # --- filas de datos ---
    registros = []
    for fila in datos:
        codigo = _a_texto(fila[idx_codigo])
        if not codigo:
            continue
        registro = {
            COL_CODIGO: codigo,
            COL_CONCEPTO: _a_texto(fila[idx_concepto]),
        }
        for clave, i in zip(claves, indices):
            registro[clave] = fila[i]
        registros.append(registro)

    if not registros:
        return None, [], "No hay filas con datos para procesar (todas tienen el código vacío)."

    return pd.DataFrame(registros), fechas, "OK"


def transformar(df_entrada: pd.DataFrame, fechas_columnas: list,
                agrupar_por_fecha: bool = False):
    """
    df normalizado + fechas por columna → (df_resultado, mensaje).
    Por defecto genera un asiento por columna; con agrupar_por_fecha=True
    junta en un mismo asiento todas las columnas del mismo mes.
    """
    df = df_entrada.copy()
    claves = [c for c in df.columns if str(c).startswith(PREFIJO_MES)]

    if not claves:
        return None, "No se encontraron columnas de meses para procesar."
    if len(claves) != len(fechas_columnas):
        return None, "Desalineación entre columnas de meses y fechas de encabezado."

    df["Orden_Original"] = range(len(df))

    for clave in claves:
        df[clave] = df[clave].apply(parsear_monto)

    df_melted = df.melt(
        id_vars=[COL_CODIGO, COL_CONCEPTO, "Orden_Original"],
        value_vars=claves,
        var_name="Columna",
        value_name="Monto",
    )

    df_melted["Monto"] = df_melted["Monto"].round(2)
    df_melted = df_melted[df_melted["Monto"] != 0].copy()

    if df_melted.empty:
        return None, "Todas las celdas están en cero. No hay nada para importar."

    posiciones = {clave: i for i, clave in enumerate(claves)}
    fechas = {clave: fechas_columnas[i] for i, clave in enumerate(claves)}

    df_melted["Pos"] = df_melted["Columna"].map(posiciones)
    df_melted["Fecha Imputacion"] = (
        pd.to_datetime(df_melted["Columna"].map(fechas)) + pd.offsets.MonthEnd(0)
    )

    # Un asiento por columna (default) o uno por mes (agrupado)
    claves_grupo = ["Fecha Imputacion"] if agrupar_por_fecha else ["Fecha Imputacion", "Pos"]

    df_melted.sort_values(by=claves_grupo + ["Orden_Original"], inplace=True)
    df_melted["Nro. Asiento"] = df_melted.groupby(claves_grupo, sort=True).ngroup() + 1
    df_melted["Nro. Pase"] = df_melted.groupby("Nro. Asiento").cumcount() + 1

    df_final = df_melted[
        ["Nro. Asiento", "Nro. Pase", "Fecha Imputacion", COL_CODIGO, COL_CONCEPTO, "Monto"]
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
    df_final.reset_index(drop=True, inplace=True)

    # --- validación de partida doble (por asiento) ---
    sumas = df_final.groupby("Nro. Asiento")["Monto"].sum().round(2)
    desbalanceados = sumas[sumas != 0]

    if not desbalanceados.empty:
        referencia = df_melted.groupby("Nro. Asiento").agg(
            Fecha=("Fecha Imputacion", "first"), Pos=("Pos", "first")
        )
        lineas = []
        for nro, dif in desbalanceados.items():
            fecha = referencia.loc[nro, "Fecha"].strftime("%d/%m/%Y")
            col = int(referencia.loc[nro, "Pos"]) + 1
            ubicacion = f"{fecha}" if agrupar_por_fecha else f"{fecha} — columna de montos n° {col}"
            lineas.append(f"• Asiento #{nro} ({ubicacion}): diferencia {_fmt_ar(dif)}")

        mensaje = (
            "⚖️ Hay asientos que no balancean. No genero el archivo.\n\n"
            + "\n".join(lineas)
        )
        if desbalanceados.abs().max() < 1:
            mensaje += (
                "\n\n💡 Son diferencias de centavos: al copiar desde Excel se pega el "
                "número **tal como se ve en pantalla**, ya redondeado. Ampliá los "
                "decimales en el papel antes de copiar, o usá la solapa "
                "«Subir archivo Excel», que lee el valor real de la celda."
            )
        return None, mensaje

    return df_final, "OK"


def procesar_filas(filas: list[list], agrupar_por_fecha: bool = False):
    """Atajo: filas crudas → (df_resultado, mensaje)."""
    df, fechas, mensaje = normalizar_bloque(filas)
    if df is None:
        return None, mensaje
    return transformar(df, fechas, agrupar_por_fecha)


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
    las fechas, borra columnas o repite un mes según su período."""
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

        **📁 Subir archivo Excel** (más fiel: lee el valor real de cada celda)
        1. Subí el Excel del papel de trabajo.
        2. Elegí la hoja donde están los datos.
        3. Apretá Procesar.

        En ambos casos las columnas de meses son las que vengan en tu papel
        — no hay que configurar período ni meses por separado. Soporta
        cualquier combinación: año calendario completo, ejercicios fiscales
        cross-year, meses sueltos y **columnas repetidas del mismo mes**.

        **Cada columna es un asiento.** Si necesitás dos asientos imputados al
        mismo mes (por ejemplo, pago de DDJJ por ARCA y otro por proveedores),
        poné dos columnas con la misma fecha: salen como dos asientos separados
        con la misma fecha de imputación.

        Si algún asiento no balancea, la herramienta avisa y **no genera el
        archivo**.

        💡 Los montos aceptan formato argentino (`487.000,66`), anglo
        (`487000.66`) o contable con paréntesis (`(487.000,66)`).
        """
    )

# --- Carga de datos ---
st.subheader("1. Cargar el asiento")

agrupar = st.checkbox(
    "Agrupar en un solo asiento las columnas con la misma fecha",
    value=False,
    help=(
        "Desactivado (recomendado): cada columna del papel genera su propio "
        "asiento, aunque dos columnas compartan la fecha. Activalo sólo si "
        "querés que las columnas del mismo mes se consoliden en un único asiento."
    ),
    key="agrupar_onvio",
)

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
        "'Código'), copiá con `Ctrl+C`, y pegá acá abajo con `Ctrl+V`. "
        "Ojo: Excel copia el número **como se ve** (redondeado); si el papel "
        "muestra menos decimales de los que tiene, el asiento puede diferir por "
        "centavos. En ese caso ampliá decimales o subí el archivo."
    )

    texto_pegado = st.text_area(
        "Contenido pegado",
        height=300,
        placeholder=(
            "Código\tConcepto\t31/01/2025\t28/02/2025\t28/02/2025\n"
            "1.1.03.02.02\tDeudores Varios\t487000.66\t500150.08\t120000.00\n"
            "4.1.01.03.04\tVentas\t-487000.66\t-500150.08\t-120000.00"
        ),
        key="texto_pegado_onvio",
    )

    if st.button("Procesar contenido pegado", type="primary", key="btn_pegado"):
        if not texto_pegado.strip():
            mensaje = "Pegá primero el contenido desde Excel."
        else:
            try:
                filas = leer_pegado(texto_pegado)
                with st.spinner("Procesando..."):
                    df_resultado, mensaje = procesar_filas(filas, agrupar)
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
        help="Plantilla con Código, Concepto y 12 columnas (fin de mes del año actual) y dos filas de ejemplo balanceadas. Ajustá fechas, agregá/borrá columnas o repetí un mes según tu período.",
        key="btn_descargar_modelo",
    )

    archivo = st.file_uploader(
        "Excel del asiento",
        type=["xlsx", "xls"],
        key="archivo_onvio",
    )

    hojas = []
    if archivo is not None:
        try:
            archivo.seek(0)
            with pd.ExcelFile(archivo) as xls:
                hojas = xls.sheet_names
        except Exception as e:
            st.warning(f"No pude leer las hojas del archivo: {e}")

    if hojas:
        indice_default = hojas.index("Hoja1") if "Hoja1" in hojas else 0
        nombre_hoja = st.selectbox(
            "Hoja del Excel",
            options=hojas,
            index=indice_default,
            help="Pestaña dentro del Excel donde están los datos.",
            key="hoja_onvio",
        )
    else:
        nombre_hoja = st.text_input(
            "Nombre de la hoja",
            value="Hoja1",
            help="Nombre de la pestaña dentro del Excel donde están los datos.",
        )

    if st.button("Procesar (Excel)", type="primary", disabled=not archivo, key="btn_excel"):
        try:
            filas = leer_excel(archivo, nombre_hoja)
            with st.spinner("Procesando..."):
                df_resultado, mensaje = procesar_filas(filas, agrupar)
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
        col3.metric("Suma de montos", _fmt_ar(df_resultado["Monto"].sum()))

        with st.expander("Vista previa", expanded=True):
            st.dataframe(df_resultado, use_container_width=True, hide_index=True)

        resumen = (
            df_resultado.groupby("Nro. Asiento")
            .agg(**{
                "Fecha Imputacion": ("Fecha Imputacion", "first"),
                "Líneas": ("Nro. Pase", "count"),
                "Débitos": ("Monto", lambda s: s[s > 0].sum()),
                "Créditos": ("Monto", lambda s: s[s < 0].sum()),
            })
            .reset_index()
        )
        with st.expander(f"Resumen por asiento ({len(resumen)})"):
            st.dataframe(resumen, use_container_width=True, hide_index=True)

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
