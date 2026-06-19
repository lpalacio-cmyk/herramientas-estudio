"""
Procesador F.931 (ARCA) — versión web
--------------------------------------
Lee la capa de texto de los PDF del formulario 931 con pdfplumber (sin OCR) y
arma una grilla consolidada por período, lista para pegar en el papel de
trabajo o exportar a Excel.

Flujo de uso:
  1. Se suben los F.931 de una empresa (uno por período; en general 12 meses).
  2. De cada PDF se extrae, leyendo el texto embebido (no imagen):
       - Período, secuencia (original / rectificativa), CUIT, Razón Social, Empleados
       - Suma de Rem. 1 y Suma de Rem. 9
       - Sección VIII completa (Montos que se ingresan), en forma GENÉRICA:
         se capturan TODOS los códigos/descripciones que aparezcan, incluidas
         variantes como el desglose SIPA / No SIPA. No hay lista fija de códigos.
       - Conciliación de contribuciones (devengado / retención aplicada / a pagar):
         solo se muestra si algún período tiene retenciones (caso constructoras).
  3. La grilla es editable en pantalla; se puede copiar/pegar o descargar el Excel.

Notas:
  - Los F.931 descargados de ARCA son PDF con texto nativo, por lo que la
    extracción es determinística y exacta. Si un PDF viniera escaneado (sin capa
    de texto), se informa y se omite (hay que subir el PDF original de ARCA).
"""

import io
import re
from datetime import datetime

import pandas as pd
import streamlit as st

try:
    import pdfplumber
except ImportError:
    pdfplumber = None


# ============================================================
#  Constantes
# ============================================================

# Monto formato AR: 1.234.567,89  |  0,00  |  705,24  (con signo opcional)
MONTO = r"-?\d{1,3}(?:\.\d{3})*,\d{2}"

# Orden y etiqueta de los conceptos conocidos de la Sección VIII.
# El orden replica el del papel de trabajo (contribución y aporte, S.S. y O.S.).
# clave = (codigo, descripción EXACTA de ARCA) -> etiqueta a mostrar
ORDEN_VIII = [
    ("351", "Contribuciones de Seguridad Social",    "351 - Contribuciones S.S."),
    ("351", "Contribuciones S.S. SIPA",              "351 - Contrib. S.S. SIPA"),
    ("351", "Contribuciones S.S. No SIPA",           "351 - Contrib. S.S. No SIPA"),
    ("301", "Aportes de Seguridad Social",           "301 - Aportes S.S."),
    ("352", "Contribuciones de Obra Social",         "352 - Contribuciones O.S."),
    ("302", "Aportes de Obra Social",                "302 - Aportes O.S."),
    ("312", "L.R.T.",                                "312 - L.R.T."),
    ("028", "Seguro Colectivo de Vida Obligatorio",  "028 - Seg. Colectivo Vida"),
    ("360", "Contribuciones RENATRE",                "360 - Contrib. RENATRE"),
    ("270", "Vales Alimentarios/Cajas de alimentos", "270 - Vales Alimentarios"),
    ("935", "Seg. Sepelio UATRE",                    "935 - Seg. Sepelio UATRE"),
]
ETIQUETA_VIII = {(c, d): e for c, d, e in ORDEN_VIII}

CONCEPTO_COL = "Concepto"


# ============================================================
#  Helpers numéricos
# ============================================================

def parsear_monto(s):
    """'5.552.957,18' -> 5552957.18 ; None/''/'—' -> None."""
    if s is None:
        return None
    s = str(s).strip()
    if s in ("", "—", "REVISAR"):
        return None
    try:
        return float(s.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def fmt_monto(v):
    """5552957.18 -> '5.552.957,18' ; None -> ''."""
    if v is None:
        return ""
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ============================================================
#  Extracción (capa de texto, sin OCR)
# ============================================================

def _texto_pdf(pdf_bytes: bytes) -> str:
    """Texto concatenado de TODAS las páginas (la Sección VIII a veces sigue en la pág. 2)."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages)


def extraer_datos_f931(pdf_bytes: bytes) -> dict:
    """Extrae todos los datos de un PDF F.931. Los faltantes quedan en None."""
    r = {
        "periodo": None, "secuencia": None, "cuit": None, "razon_social": None,
        "empleados": None, "rem_1": None, "rem_9": None,
        "viii": [],  # lista de (codigo, descripcion, monto)
        "dev_ss": None, "ret_ss": None, "pagar_ss": None,
        "dev_os": None, "ret_os": None, "pagar_os": None,
        "es_constructora": False,
        "errores": [],
    }

    if pdfplumber is None:
        r["errores"].append("Falta la librería pdfplumber en el entorno.")
        return r

    try:
        t = _texto_pdf(pdf_bytes)
    except Exception as e:
        r["errores"].append(f"No se pudo abrir el PDF: {e}")
        return r

    if not t.strip():
        r["errores"].append(
            "El PDF no tiene capa de texto (parece escaneado o una imagen). "
            "Subí el PDF original descargado de ARCA."
        )
        return r

    # Período (ej.: '05/2026 Servicios Eventuales')
    m = re.search(r"(\d{2}/\d{4})\s+Servicios Eventuales", t)
    if m:
        r["periodo"] = m.group(1)
    else:
        r["errores"].append("Período no detectado")

    # Secuencia: 0 = original, 1/9 = rectificativa
    m = re.search(r"Rect\.\s*\(1/9\):\s*(\d)", t)
    if m:
        r["secuencia"] = m.group(1)

    # CUIT
    m = re.search(r"C\.U\.I\.T\.\s*(\d{2}-\d{8}-\d)", t)
    if m:
        r["cuit"] = m.group(1)

    # Razón Social: línea siguiente al rótulo; termina en el Nro. Verificador (6 dígitos)
    lineas = t.split("\n")
    for i, l in enumerate(lineas):
        if "Apellido y Nombre o Razón Social" in l and i + 1 < len(lineas):
            sig = lineas[i + 1]
            mm = re.match(r"^(.+?)\s+(\d{6})\s+Suma de Rem", sig) or re.match(r"^(.+?)\s+(\d{6})\b", sig)
            r["razon_social"] = mm.group(1).strip() if mm else sig.strip()
            break

    # Empleados en nómina
    m = re.search(r"Empleados en nómina:\s*(\d+)", t)
    if m:
        r["empleados"] = int(m.group(1))

    # Suma de Rem. 1 y 9
    for n in (1, 9):
        m = re.search(rf"Suma de Rem\.\s*{n}:\s*({MONTO})", t)
        if m:
            r[f"rem_{n}"] = parsear_monto(m.group(1))

    # Conciliación contribuciones (secciones I y II, dos columnas por línea)
    m = re.search(rf"Subtotal contribuciones S\.S\.\s*({MONTO})\s+Subtotal contribuciones O\.S\.\s*({MONTO})", t)
    if m:
        r["dev_ss"], r["dev_os"] = parsear_monto(m.group(1)), parsear_monto(m.group(2))
    m = re.search(rf"Retenciones S\.S\.\s*({MONTO})\s+Retenciones O\.S\.\s*({MONTO})", t)
    if m:
        r["ret_ss"], r["ret_os"] = parsear_monto(m.group(1)), parsear_monto(m.group(2))
    m = re.search(rf"Contribuciones S\.S\. a pagar\s*({MONTO})\s+Contribuciones O\.S\. a pagar\s*({MONTO})", t)
    if m:
        r["pagar_ss"], r["pagar_os"] = parsear_monto(m.group(1)), parsear_monto(m.group(2))

    r["es_constructora"] = bool((r["ret_ss"] or 0) > 0 or (r["ret_os"] or 0) > 0)

    # Sección VIII — GENÉRICA: capturar todas las parejas (código - descripción  monto).
    # Cada línea trae dos pares (dos columnas); finditer los separa sin problema.
    idx = t.find("VIII - MONTOS QUE SE INGRESAN")
    if idx >= 0:
        bloque = t[idx:]
        fin = bloque.find("Forma de Pago")
        if fin > 0:
            bloque = bloque[:fin]
        patron = re.compile(rf"(\d{{3}})\s*-\s*(.+?)\s+({MONTO})")
        vistos = set()
        for mm in patron.finditer(bloque):
            cod, desc, monto = mm.group(1), mm.group(2).strip(), parsear_monto(mm.group(3))
            clave = (cod, desc)
            if clave in vistos:
                continue
            vistos.add(clave)
            r["viii"].append((cod, desc, monto))
    else:
        r["errores"].append("No se encontró la Sección VIII")

    return r


# ============================================================
#  Construcción del reporte (estructura por secciones)
# ============================================================

def _orden_clave_viii(clave):
    """Orden canónico: conceptos conocidos primero (en el orden del papel de
    trabajo), luego los desconocidos ordenados por código."""
    cod, desc = clave
    for i, (c, d, _) in enumerate(ORDEN_VIII):
        if c == cod and d == desc:
            return (0, i)
    return (1, cod, desc)


def _etiqueta_viii(clave):
    return ETIQUETA_VIII.get(clave, f"{clave[0]} - {clave[1]}")


def construir_reporte(resultados):
    """
    Devuelve (secciones, columnas, hay_constructora).
      secciones = lista de (titulo, [(etiqueta, tipo, {periodo: valor_str})])
        tipo ∈ {'dato', 'viii', 'total', 'conc'}
      columnas  = períodos ordenados cronológicamente
    """
    validos = [r for r in resultados if r.get("periodo")]

    # Dedup por período: si se repite, queda el último subido (la última rectificativa)
    by_periodo = {}
    for r in validos:
        by_periodo[r["periodo"]] = r
    validos = list(by_periodo.values())

    def clave_periodo(r):
        mm, yy = r["periodo"].split("/")
        return (int(yy), int(mm))
    validos.sort(key=clave_periodo)

    columnas = [r["periodo"] for r in validos]
    hay_constructora = any(r.get("es_constructora") for r in validos)

    # Mapa período -> {(cod, desc): monto}
    viii_por_periodo = {r["periodo"]: {(c, d): m for c, d, m in r["viii"]} for r in validos}

    # Unión de conceptos VIII presentes en cualquier período, en orden canónico
    claves_viii = set()
    for r in validos:
        for c, d, _ in r["viii"]:
            claves_viii.add((c, d))
    claves_viii = sorted(claves_viii, key=_orden_clave_viii)

    secciones = []

    # --- Bloque 1: Datos ---
    datos = []
    for etiq, campo in [("Empleados", "empleados"), ("Suma de Rem. 1", "rem_1"), ("Suma de Rem. 9", "rem_9")]:
        vals = {}
        for r in validos:
            v = r.get(campo)
            if campo == "empleados":
                vals[r["periodo"]] = "" if v is None else str(v)
            else:
                vals[r["periodo"]] = fmt_monto(v)
        datos.append((etiq, "dato", vals))
    secciones.append(("DATOS", datos))

    # --- Bloque 2: Sección VIII + total ---
    viii = []
    for clave in claves_viii:
        vals = {}
        for r in validos:
            m = viii_por_periodo[r["periodo"]].get(clave)
            vals[r["periodo"]] = fmt_monto(m) if m is not None else ""
        viii.append((_etiqueta_viii(clave), "viii", vals))
    # Total VIII = suma de todo lo que se ingresa
    vals_total = {}
    for r in validos:
        suma = sum((m or 0) for _, _, m in r["viii"])
        vals_total[r["periodo"]] = fmt_monto(suma)
    viii.append(("TOTAL VIII", "total", vals_total))
    secciones.append(("SECCIÓN VIII — MONTOS QUE SE INGRESAN", viii))

    # --- Bloque 3: Conciliación (solo constructoras) ---
    if hay_constructora:
        conc = []
        for etiq, campo in [
            ("Contrib. S.S. devengadas", "dev_ss"),
            ("Retención aplic. S.S.", "ret_ss"),
            ("Contrib. S.S. a pagar", "pagar_ss"),
            ("Contrib. O.S. devengadas", "dev_os"),
            ("Retención aplic. O.S.", "ret_os"),
            ("Contrib. O.S. a pagar", "pagar_os"),
        ]:
            vals = {r["periodo"]: fmt_monto(r.get(campo)) for r in validos}
            conc.append((etiq, "conc", vals))
        secciones.append(("CONCILIACIÓN CONTRIBUCIONES (constructoras)", conc))

    return secciones, columnas, hay_constructora


def reporte_a_df(secciones, columnas):
    """Aplana las secciones a un DataFrame editable (Concepto + columnas de período)
    y devuelve la lista de tipos por fila (alineada al DataFrame)."""
    filas, tipos = [], []
    for _titulo, items in secciones:
        for etiqueta, tipo, vals in items:
            fila = {CONCEPTO_COL: etiqueta}
            for col in columnas:
                fila[col] = vals.get(col, "")
            filas.append(fila)
            tipos.append(tipo)
    df = pd.DataFrame(filas, columns=[CONCEPTO_COL] + columnas)
    return df, tipos


# ============================================================
#  Exportación a Excel
# ============================================================

def reporte_a_excel(secciones, columnas, info_cliente) -> bytes:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    NAVY = "102250"
    TOTAL_FILL = "D9E1F2"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "F931"

    f_titulo = Font(bold=True, size=13, color=NAVY)
    f_meta = Font(size=10, color="404040")
    f_seccion = Font(bold=True, size=10, color="FFFFFF")
    fill_seccion = PatternFill("solid", start_color=NAVY, end_color=NAVY)
    f_hdr = Font(bold=True, size=10, color="FFFFFF")
    fill_hdr = PatternFill("solid", start_color=NAVY, end_color=NAVY)
    f_total = Font(bold=True, size=10)
    fill_total = PatternFill("solid", start_color=TOTAL_FILL, end_color=TOTAL_FILL)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")

    ncols = 1 + len(columnas)

    # Encabezado
    ws.cell(row=1, column=1, value="Resumen F.931").font = f_titulo
    ws.cell(row=2, column=1, value=f"Cliente: {info_cliente.get('razon_social') or '—'}").font = f_meta
    ws.cell(row=3, column=1, value=f"CUIT: {info_cliente.get('cuit') or '—'}").font = f_meta
    ws.cell(row=4, column=1, value=f"Generado: {datetime.now().strftime('%d/%m/%Y %H:%M')}").font = f_meta

    # Fila de encabezados (períodos)
    fila = 6
    c = ws.cell(row=fila, column=1, value="Concepto")
    c.font = f_hdr; c.fill = fill_hdr; c.alignment = left
    for j, col in enumerate(columnas, start=2):
        c = ws.cell(row=fila, column=j, value=col)
        c.font = f_hdr; c.fill = fill_hdr; c.alignment = center
    fila += 1

    # Secciones
    for titulo, items in secciones:
        ws.merge_cells(start_row=fila, start_column=1, end_row=fila, end_column=ncols)
        c = ws.cell(row=fila, column=1, value=titulo)
        c.font = f_seccion; c.fill = fill_seccion; c.alignment = left
        fila += 1

        for etiqueta, tipo, vals in items:
            es_total = (tipo == "total")
            c0 = ws.cell(row=fila, column=1, value=etiqueta)
            c0.alignment = left
            if es_total:
                c0.font = f_total
            for j, col in enumerate(columnas, start=2):
                v = vals.get(col, "")
                cell = ws.cell(row=fila, column=j)
                if v == "" or v is None:
                    cell.value = None
                elif etiqueta == "Empleados":
                    try:
                        cell.value = int(v)
                        cell.number_format = "#,##0"
                    except ValueError:
                        cell.value = v
                else:
                    n = parsear_monto(v)
                    if n is None:
                        cell.value = v
                    else:
                        cell.value = n
                        cell.number_format = "#,##0.00"
                cell.alignment = center
                if es_total:
                    cell.font = f_total
            if es_total:
                for j in range(1, ncols + 1):
                    ws.cell(row=fila, column=j).fill = fill_total
            fila += 1

    # Anchos y panes
    ws.column_dimensions["A"].width = 34
    for j in range(2, ncols + 1):
        ws.column_dimensions[get_column_letter(j)].width = 16
    ws.freeze_panes = "B7"

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer.getvalue()


# ============================================================
#  Interfaz
# ============================================================

def main():
    st.title("📄 Procesador F.931")
    st.markdown(
        "Subí los PDF del formulario 931 descargados de ARCA (uno por período) y "
        "obtené un resumen consolidado con todos los datos clave organizados por "
        "mes. Los valores se leen directamente del PDF; podés corregirlos en "
        "pantalla antes de descargar."
    )

    with st.expander("¿Cómo lo uso?"):
        st.markdown(
            """
            1. Descargá de ARCA los F.931 de los meses que necesités (en general 12).
               Pueden tener cualquier nombre — el período se detecta del propio PDF.
               Si hay rectificativas, subí siempre la última de cada período.
            2. Subí todos los PDF juntos abajo y apretá **Procesar**.
            3. Revisá la grilla. Las celdas vacías son conceptos que ese F.931 no
               trae; si algún dato faltara, lo completás a mano.
            4. Copiá y pegá la grilla en tu papel de trabajo (`Ctrl+C` / `Ctrl+V`),
               o descargá el Excel consolidado.

            **Qué extrae:** Empleados, Suma de Rem. 1 y 9, y toda la Sección VIII
            (Montos que se ingresan) con cada código que aparezca, incluido el
            desglose SIPA / No SIPA. Para constructoras (cuando hay retenciones)
            agrega un bloque de conciliación: contribuciones devengadas, retención
            aplicada y neto a pagar, para S.S. y O.S.
            """
        )

    archivos = st.file_uploader(
        "PDF del F.931",
        type=["pdf"],
        accept_multiple_files=True,
        help="Podés subir varios PDF juntos (uno por período).",
    )

    if archivos:
        st.caption(f"📑 {len(archivos)} archivo(s) cargado(s).")

    if "f931_resultados" not in st.session_state:
        st.session_state.f931_resultados = None

    if st.button("Procesar PDF", type="primary", disabled=not archivos):
        resultados = []
        avisos = []
        progreso = st.progress(0, text="Procesando...")
        for i, archivo in enumerate(archivos):
            progreso.progress((i + 1) / len(archivos), text=f"Leyendo {archivo.name}...")
            try:
                datos = extraer_datos_f931(archivo.getvalue())
                datos["_archivo"] = archivo.name
                resultados.append(datos)
                if datos["errores"]:
                    avisos.append((archivo.name, datos["errores"]))
            except Exception as e:
                avisos.append((archivo.name, [f"Error inesperado: {e}"]))
        progreso.empty()
        st.session_state.f931_resultados = resultados

        if avisos:
            with st.expander("⚠️ Avisos del procesamiento", expanded=True):
                for nombre, errs in avisos:
                    st.markdown(f"**{nombre}**: {', '.join(errs)}")

    # ---------- Grilla ----------
    if not st.session_state.f931_resultados:
        return

    resultados = st.session_state.f931_resultados
    validos = [r for r in resultados if r.get("periodo")]
    invalidos = [r for r in resultados if not r.get("periodo")]

    if invalidos:
        st.warning(
            f"⚠️ {len(invalidos)} archivo(s) sin período detectable, no se incluyeron: "
            + ", ".join(r.get("_archivo", "?") for r in invalidos)
        )

    if not validos:
        st.error("Ningún PDF se pudo procesar. Verificá que sean F.931 válidos de ARCA.")
        return

    razon = next((r["razon_social"] for r in validos if r.get("razon_social")), "—")
    cuit_detectado = next((r["cuit"] for r in validos if r.get("cuit")), None)

    st.divider()
    st.subheader("Datos del cliente")
    col_a, col_b = st.columns(2)
    with col_a:
        st.text_input("Razón Social", value=razon, disabled=True)
    with col_b:
        cuit_input = st.text_input(
            "CUIT", value=cuit_detectado or "", placeholder="30-XXXXXXXX-X",
            help="Si quedó vacío, completalo manualmente.",
        )

    secciones, columnas, hay_constructora = construir_reporte(validos)
    df_grilla, tipos = reporte_a_df(secciones, columnas)

    st.divider()
    st.subheader("Datos por período")

    col1, col2 = st.columns(2)
    with col1:
        st.metric("Períodos procesados", len(columnas))
    with col2:
        st.metric("Conciliación constructora", "Sí" if hay_constructora else "No")

    st.markdown(
        "Podés editar cualquier celda. Después copiá y pegá la grilla en tu papel "
        "de trabajo, o descargá el Excel."
    )

    column_config = {
        CONCEPTO_COL: st.column_config.TextColumn(CONCEPTO_COL, disabled=True, width="large")
    }
    for col in columnas:
        column_config[col] = st.column_config.TextColumn(col, width="small")

    df_editado = st.data_editor(
        df_grilla,
        column_config=column_config,
        hide_index=True,
        use_container_width=True,
        key="grilla_f931",
    )

    # Validación: TOTAL VIII vs suma de los códigos VIII (en vivo, sobre lo editado)
    idx_total = next((i for i, t in enumerate(tipos) if t == "total"), None)
    idx_viii = [i for i, t in enumerate(tipos) if t == "viii"]
    discrepancias = []
    if idx_total is not None:
        for col in columnas:
            suma = sum((parsear_monto(df_editado.iloc[i][col]) or 0) for i in idx_viii)
            total = parsear_monto(df_editado.iloc[idx_total][col])
            if total is not None and abs(suma - total) > 0.01:
                discrepancias.append((col, suma, total))

    if discrepancias:
        st.warning("⚠️ El TOTAL VIII no coincide con la suma de los códigos (¿editaste un código sin actualizar el total?):")
        for col, suma, total in discrepancias:
            st.caption(f"   {col}: códigos suman {fmt_monto(suma)}  vs  TOTAL {fmt_monto(total)}")
    else:
        st.success("✅ Datos consistentes.")

    # Descarga
    st.divider()
    st.subheader("Descargar Excel")

    # Reconstruir las secciones con los valores editados (manteniendo títulos/tipos/orden)
    pos = 0
    secciones_export = []
    for titulo, items in secciones:
        nuevos = []
        for etiqueta, tipo, _vals in items:
            vals_edit = {col: df_editado.iloc[pos][col] for col in columnas}
            nuevos.append((etiqueta, tipo, vals_edit))
            pos += 1
        secciones_export.append((titulo, nuevos))

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    nombre_archivo = f"F931_Resumen_{timestamp}.xlsx"
    info_cliente = {"razon_social": razon, "cuit": cuit_input}
    excel_bytes = reporte_a_excel(secciones_export, columnas, info_cliente)

    st.download_button(
        label=f"⬇️ Descargar {nombre_archivo}",
        data=excel_bytes,
        file_name=nombre_archivo,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
        use_container_width=True,
    )

    st.caption(
        "💡 También podés seleccionar las celdas de la grilla con el mouse y copiar "
        "(`Ctrl+C`) para pegar directo en tu papel de trabajo de Excel."
    )


main()
