"""
paginas/central_deudores.py

Consulta la Central de Deudores del BCRA (situación actual, histórico y
cheques rechazados) para un CUIT/CUIL/CDI dado. Muestra los resultados en
pantalla y permite descargar un informe Excel.

API pública del BCRA: https://api.bcra.gob.ar/centraldedeudores/v1.0
Los montos vienen en MILES DE PESOS — siempre se multiplican por 1000
antes de mostrar/exportar.
"""
from __future__ import annotations

import io
import re
from datetime import datetime

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
import xlsxwriter  # noqa: F401  - asegura dependencia explicita
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# === CONFIG ================================================================

API_BASE = "https://api.bcra.gob.ar/centraldedeudores/v1.0"
TIMEOUT = 15
HEADERS = {"User-Agent": "WL-Hnos-Herramientas/1.0"}

MESES_ES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]

SITUACION_TEXTO = {
    1: "Normal",
    2: "Riesgo bajo (seguimiento especial)",
    3: "Riesgo medio (con problemas)",
    4: "Riesgo alto (alto riesgo de insolvencia)",
    5: "Irrecuperable",
    6: "Irrecuperable por disposición técnica",
}

SITUACION_COLOR = {
    1: "#16a34a",
    2: "#84cc16",
    3: "#f59e0b",
    4: "#ea580c",
    5: "#dc2626",
    6: "#9333ea",
}

COLOR_NAVY = "#102250"
COLOR_CYAN = "#1595BC"


# === HELPERS ===============================================================

def limpiar_cuit(raw: str) -> str:
    """Quita guiones, espacios y caracteres no numéricos."""
    return re.sub(r"\D", "", raw or "")


def formatear_cuit(cuit: str) -> str:
    """11 dígitos → XX-XXXXXXXX-X."""
    if len(cuit) != 11:
        return cuit
    return f"{cuit[:2]}-{cuit[2:10]}-{cuit[10]}"


def formatear_pesos(monto: float | int | None) -> str:
    if monto is None or pd.isna(monto):
        return ""
    return f"$ {monto:,.0f}".replace(",", ".")


def parsear_periodo(periodo: str) -> tuple[int, int] | None:
    """Acepta 'YYYYMM' o 'YYYY-MM'. Devuelve (año, mes) o None."""
    if not periodo:
        return None
    s = str(periodo).strip()
    digits = re.sub(r"\D", "", s)
    if len(digits) != 6:
        return None
    try:
        anio = int(digits[:4])
        mes = int(digits[4:])
        if not (1 <= mes <= 12):
            return None
        return anio, mes
    except ValueError:
        return None


def formatear_periodo(periodo: str) -> str:
    parsed = parsear_periodo(periodo)
    if not parsed:
        return str(periodo or "")
    anio, mes = parsed
    return f"{MESES_ES[mes - 1]} {anio}"


def periodo_sort_key(periodo: str) -> int:
    parsed = parsear_periodo(periodo)
    if not parsed:
        return 0
    anio, mes = parsed
    return anio * 100 + mes


def check_mark(val) -> str:
    return "✓" if bool(val) else ""


# === API ===================================================================

# Sesión con reintentos automáticos. urllib3 maneja el backoff (1s, 2s) y
# decide qué reintentar; 404 y 400 quedan fuera de status_forcelist así que
# pasan tal cual. Connection reset / timeouts se reintentan al ser
# transport-level (Retry los cubre por defecto).
_retry = Retry(
    total=3,
    connect=3,
    read=3,
    status=3,
    backoff_factor=1,
    status_forcelist=[502, 503, 504],
    allowed_methods=["GET"],
    raise_on_status=False,
)
_adapter = HTTPAdapter(max_retries=_retry)
_session = requests.Session()
_session.mount("https://", _adapter)
_session.mount("http://", _adapter)


def _consultar(endpoint: str, cuit: str) -> tuple[int, dict | None]:
    """Devuelve (status_code, payload). payload=None si no hay body JSON."""
    url = f"{API_BASE}/{endpoint}/{cuit}"
    resp = _session.get(url, headers=HEADERS, timeout=TIMEOUT)
    try:
        data = resp.json() if resp.content else None
    except ValueError:
        data = None
    return resp.status_code, data


MSG_BCRA_CAIDO = "El BCRA no respondió tras 3 intentos. Probá nuevamente en unos minutos."


def consultar_bcra(cuit: str) -> dict:
    """Hace los 3 GETs. Devuelve dict con 'deudas','historicas','cheques' y
    'errores' (lista de mensajes para mostrar con st.error)."""
    out: dict = {
        "deudas": None,
        "historicas": None,
        "cheques": None,
        "deudas_404": False,
        "historicas_404": False,
        "cheques_404": False,
        "denominacion": None,
        "errores": [],
    }

    try:
        st_d, d_d = _consultar("Deudas", cuit)
        if st_d == 200 and d_d:
            out["deudas"] = d_d.get("results") or {}
            out["denominacion"] = (out["deudas"] or {}).get("denominacion")
        elif st_d == 404:
            out["deudas_404"] = True
        elif st_d >= 500:
            out["errores"].append(MSG_BCRA_CAIDO)
        else:
            out["errores"].append(f"Error consultando Deudas (HTTP {st_d}).")
    except requests.Timeout:
        out["errores"].append(MSG_BCRA_CAIDO)
    except requests.ConnectionError:
        out["errores"].append(MSG_BCRA_CAIDO)
    except requests.RequestException as exc:
        out["errores"].append(f"Error de red consultando Deudas: {exc}")

    try:
        st_h, d_h = _consultar("Deudas/Historicas", cuit)
        if st_h == 200 and d_h:
            out["historicas"] = d_h.get("results") or {}
            if not out["denominacion"]:
                out["denominacion"] = (out["historicas"] or {}).get("denominacion")
        elif st_h == 404:
            out["historicas_404"] = True
    except requests.RequestException:
        out["historicas_404"] = True

    try:
        st_c, d_c = _consultar("Deudas/ChequesRechazados", cuit)
        if st_c == 200 and d_c:
            out["cheques"] = d_c.get("results") or {}
            if not out["denominacion"]:
                out["denominacion"] = (out["cheques"] or {}).get("denominacion")
        elif st_c == 404:
            out["cheques_404"] = True
    except requests.RequestException:
        out["cheques_404"] = True

    return out


# === TRANSFORMACIONES ======================================================

def deudas_actuales_df(deudas: dict | None) -> pd.DataFrame:
    """Aplana la respuesta de /Deudas a una fila por entidad."""
    if not deudas:
        return pd.DataFrame()
    filas = []
    periodos = deudas.get("periodos") or []
    if not periodos:
        return pd.DataFrame()
    # El primer periodo es el más reciente
    periodo_actual = periodos[0]
    for ent in periodo_actual.get("entidades") or []:
        sit = ent.get("situacion")
        monto_miles = ent.get("monto") or 0
        filas.append({
            "Entidad": ent.get("entidad") or "",
            "Situación": SITUACION_TEXTO.get(sit, str(sit) if sit else ""),
            "Monto": float(monto_miles) * 1000,
            "Días Atraso": ent.get("diasAtrasoPago") or 0,
            "Refinanciaciones": check_mark(ent.get("refinanciaciones")),
            "Recat. Obligatoria": check_mark(ent.get("recategorizacionOblig")),
            "Sit. Jurídica": check_mark(ent.get("situacionJuridica")),
            "Irrec. Disp. Técnica": check_mark(ent.get("irrecDisposicionTecnica")),
            "En Revisión": check_mark(ent.get("enRevision")),
            "Proceso Judicial": check_mark(ent.get("procesoJud")),
        })
    return pd.DataFrame(filas)


def historico_largo_df(historicas: dict | None) -> pd.DataFrame:
    """Devuelve dataframe largo: una fila por (periodo, entidad)."""
    if not historicas:
        return pd.DataFrame()
    filas = []
    for per in historicas.get("periodos") or []:
        periodo = per.get("periodo") or ""
        for ent in per.get("entidades") or []:
            sit = ent.get("situacion")
            monto_miles = ent.get("monto") or 0
            filas.append({
                "Período": periodo,
                "Período (texto)": formatear_periodo(periodo),
                "Entidad": ent.get("entidad") or "",
                "Situación (código)": sit,
                "Situación": SITUACION_TEXTO.get(sit, str(sit) if sit else ""),
                "Monto": float(monto_miles) * 1000,
                "En Revisión": check_mark(ent.get("enRevision")),
                "Proceso Judicial": check_mark(ent.get("procesoJud")),
            })
    if not filas:
        return pd.DataFrame()
    df = pd.DataFrame(filas)
    df["_sort"] = df["Período"].map(periodo_sort_key)
    df = df.sort_values(["_sort", "Entidad"]).drop(columns=["_sort"])
    return df


def cheques_df(cheques: dict | None) -> pd.DataFrame:
    """Una fila por cheque rechazado."""
    if not cheques:
        return pd.DataFrame()
    filas = []
    for causal in cheques.get("causales") or []:
        nombre_causal = causal.get("causal") or ""
        for ent in causal.get("entidades") or []:
            entidad_cod = ent.get("entidad")
            for det in ent.get("detalle") or []:
                monto_miles = det.get("monto") or 0
                filas.append({
                    "Causal": nombre_causal,
                    "Entidad": entidad_cod,
                    "N° Cheque": det.get("nroCheque") or "",
                    "Fecha Rechazo": det.get("fechaRechazo") or "",
                    "Monto": float(monto_miles) * 1000,
                    "Fecha Pago": det.get("fechaPago") or "",
                    "Fecha Pago Multa": det.get("fechaPagoMulta") or "",
                    "Estado Multa": det.get("estadoMulta") or "",
                    "Cta. Personal": check_mark(det.get("ctaPersonal")),
                    "Denom. Jurídica": det.get("denomJuridica") or "",
                    "En Revisión": check_mark(det.get("enRevision")),
                    "Proceso Judicial": check_mark(det.get("procesoJud")),
                })
    return pd.DataFrame(filas)


# === GRÁFICO ===============================================================

def grafico_historico(df_hist: pd.DataFrame) -> go.Figure:
    """Barras apiladas por situación + línea de monto total."""
    df = df_hist.copy()
    # Agregamos monto por (periodo, situacion)
    agg = (
        df.groupby(["Período", "Situación (código)"], as_index=False)["Monto"].sum()
    )
    agg["_sort"] = agg["Período"].map(periodo_sort_key)
    periodos_orden = (
        agg[["Período", "_sort"]]
        .drop_duplicates()
        .sort_values("_sort")["Período"].tolist()
    )
    etiquetas = [formatear_periodo(p) for p in periodos_orden]

    fig = go.Figure()

    for sit_code in sorted(SITUACION_TEXTO.keys()):
        sub = agg[agg["Situación (código)"] == sit_code]
        if sub.empty:
            continue
        montos = []
        for p in periodos_orden:
            v = sub[sub["Período"] == p]["Monto"].sum()
            montos.append(float(v))
        fig.add_trace(go.Bar(
            x=etiquetas,
            y=montos,
            name=f"{sit_code} · {SITUACION_TEXTO[sit_code]}",
            marker_color=SITUACION_COLOR[sit_code],
            hovertemplate="%{x}<br>%{y:,.0f} ARS<extra></extra>",
        ))

    # Línea de total
    totales = []
    for p in periodos_orden:
        totales.append(float(agg[agg["Período"] == p]["Monto"].sum()))
    fig.add_trace(go.Scatter(
        x=etiquetas,
        y=totales,
        name="Total",
        mode="lines+markers",
        line=dict(color=COLOR_CYAN, width=3),
        marker=dict(size=7),
        hovertemplate="%{x}<br>Total: %{y:,.0f} ARS<extra></extra>",
    ))

    fig.update_layout(
        barmode="stack",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Open Sans, sans-serif", color="#102250"),
        legend=dict(orientation="h", yanchor="top", y=-0.2, xanchor="center", x=0.5),
        margin=dict(t=20, b=40, l=10, r=10),
        xaxis=dict(showgrid=False),
        yaxis=dict(
            title="Monto (ARS)",
            gridcolor="#E5E7EB",
            tickformat=",.0f",
        ),
        height=420,
    )
    return fig


# === EXCEL =================================================================

def generar_excel(
    cuit: str,
    denominacion: str,
    df_deudas: pd.DataFrame,
    df_hist: pd.DataFrame,
    df_cheques: pd.DataFrame,
    ultimo_periodo_txt: str,
) -> bytes:
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})

    fmt_header = wb.add_format({
        "bold": True, "font_color": "#FFFFFF", "bg_color": COLOR_NAVY,
        "font_name": "Poppins", "font_size": 11, "align": "left",
        "valign": "vcenter", "border": 1, "border_color": "#102250",
    })
    fmt_cell = wb.add_format({
        "font_name": "Calibri", "font_size": 10, "valign": "vcenter",
    })
    fmt_money = wb.add_format({
        "font_name": "Calibri", "font_size": 10, "valign": "vcenter",
        "num_format": '"$" #,##0',
    })
    fmt_titulo_portada = wb.add_format({
        "bold": True, "font_name": "Poppins", "font_size": 16,
        "font_color": COLOR_NAVY,
    })
    fmt_label = wb.add_format({
        "bold": True, "font_name": "Open Sans", "font_size": 10,
        "font_color": COLOR_NAVY,
    })
    fmt_text = wb.add_format({
        "font_name": "Calibri", "font_size": 10,
    })

    # --- Solapa 1: Portada -------------------------------------------------
    ws = wb.add_worksheet("Portada")
    ws.set_column("A:A", 28)
    ws.set_column("B:B", 60)

    ws.write("A1", "Informe Central de Deudores BCRA", fmt_titulo_portada)
    ws.write("A3", "CUIT", fmt_label)
    ws.write("B3", formatear_cuit(cuit), fmt_text)
    ws.write("A4", "Denominación", fmt_label)
    ws.write("B4", denominacion or "—", fmt_text)
    ws.write("A5", "Fecha de consulta", fmt_label)
    ws.write("B5", datetime.now().strftime("%d/%m/%Y %H:%M"), fmt_text)
    ws.write("A6", "Último período informado", fmt_label)
    ws.write("B6", ultimo_periodo_txt or "—", fmt_text)

    ws.write("A8", "Aviso", fmt_label)
    ws.write("B8", "Situación 1 (Normal) = al día, no implica mora.", fmt_text)

    ws.write("A10", "Leyenda de situaciones", fmt_label)
    for i, code in enumerate(sorted(SITUACION_TEXTO.keys()), start=11):
        ws.write(f"A{i}", code, fmt_text)
        ws.write(f"B{i}", SITUACION_TEXTO[code], fmt_text)

    # --- Solapa 2: Deudas Actuales ----------------------------------------
    ws = wb.add_worksheet("Deudas Actuales")
    cols = ["Entidad", "Situación", "Monto", "Días Atraso", "Refinanciaciones",
            "Recat. Obligatoria", "Sit. Jurídica", "Irrec. Disp. Técnica",
            "En Revisión", "Proceso Judicial"]
    for ci, h in enumerate(cols):
        ws.write(0, ci, h, fmt_header)
    if not df_deudas.empty:
        for ri, (_, row) in enumerate(df_deudas.iterrows(), start=1):
            ws.write(ri, 0, str(row["Entidad"]), fmt_cell)
            ws.write(ri, 1, str(row["Situación"]), fmt_cell)
            ws.write_number(ri, 2, float(row["Monto"] or 0), fmt_money)
            ws.write_number(ri, 3, int(row["Días Atraso"] or 0), fmt_cell)
            ws.write(ri, 4, row["Refinanciaciones"], fmt_cell)
            ws.write(ri, 5, row["Recat. Obligatoria"], fmt_cell)
            ws.write(ri, 6, row["Sit. Jurídica"], fmt_cell)
            ws.write(ri, 7, row["Irrec. Disp. Técnica"], fmt_cell)
            ws.write(ri, 8, row["En Revisión"], fmt_cell)
            ws.write(ri, 9, row["Proceso Judicial"], fmt_cell)
    else:
        ws.write(1, 0, "Sin deudas informadas en el período actual", fmt_cell)
    _autofit(ws, cols, df_deudas)

    # --- Solapa 3: Histórico ----------------------------------------------
    ws = wb.add_worksheet("Histórico")
    cols_h = ["Período", "Entidad", "Situación (código)", "Situación (texto)",
              "Monto", "En Revisión", "Proceso Judicial"]
    for ci, h in enumerate(cols_h):
        ws.write(0, ci, h, fmt_header)
    if not df_hist.empty:
        for ri, (_, row) in enumerate(df_hist.iterrows(), start=1):
            ws.write(ri, 0, row["Período (texto)"], fmt_cell)
            ws.write(ri, 1, str(row["Entidad"]), fmt_cell)
            ws.write_number(ri, 2, int(row["Situación (código)"] or 0), fmt_cell)
            ws.write(ri, 3, str(row["Situación"]), fmt_cell)
            ws.write_number(ri, 4, float(row["Monto"] or 0), fmt_money)
            ws.write(ri, 5, row["En Revisión"], fmt_cell)
            ws.write(ri, 6, row["Proceso Judicial"], fmt_cell)
    else:
        ws.write(1, 0, "Sin histórico disponible", fmt_cell)
    _autofit(ws, cols_h, df_hist.rename(columns={"Período (texto)": "Período"}) if not df_hist.empty else df_hist)

    # --- Solapa 4: Cheques Rechazados -------------------------------------
    ws = wb.add_worksheet("Cheques Rechazados")
    cols_c = ["Causal", "Entidad", "N° Cheque", "Fecha Rechazo", "Monto",
              "Fecha Pago", "Fecha Pago Multa", "Estado Multa",
              "Cta. Personal", "Denom. Jurídica", "En Revisión",
              "Proceso Judicial"]
    for ci, h in enumerate(cols_c):
        ws.write(0, ci, h, fmt_header)
    if not df_cheques.empty:
        for ri, (_, row) in enumerate(df_cheques.iterrows(), start=1):
            ws.write(ri, 0, str(row["Causal"]), fmt_cell)
            ws.write(ri, 1, str(row["Entidad"]) if row["Entidad"] is not None else "", fmt_cell)
            ws.write(ri, 2, str(row["N° Cheque"]), fmt_cell)
            ws.write(ri, 3, str(row["Fecha Rechazo"]), fmt_cell)
            ws.write_number(ri, 4, float(row["Monto"] or 0), fmt_money)
            ws.write(ri, 5, str(row["Fecha Pago"]), fmt_cell)
            ws.write(ri, 6, str(row["Fecha Pago Multa"]), fmt_cell)
            ws.write(ri, 7, str(row["Estado Multa"]), fmt_cell)
            ws.write(ri, 8, row["Cta. Personal"], fmt_cell)
            ws.write(ri, 9, str(row["Denom. Jurídica"]), fmt_cell)
            ws.write(ri, 10, row["En Revisión"], fmt_cell)
            ws.write(ri, 11, row["Proceso Judicial"], fmt_cell)
    else:
        ws.write(1, 0, "Sin cheques rechazados informados", fmt_cell)
    _autofit(ws, cols_c, df_cheques)

    wb.close()
    buf.seek(0)
    return buf.getvalue()


def _autofit(ws, cols: list[str], df: pd.DataFrame) -> None:
    """Ajusta anchos al máximo entre header y contenido (cap 50)."""
    for ci, h in enumerate(cols):
        ancho = len(str(h))
        if not df.empty and h in df.columns:
            try:
                muestra = df[h].astype(str).map(len).max()
                ancho = max(ancho, int(muestra))
            except Exception:
                pass
        ws.set_column(ci, ci, min(max(ancho + 2, 10), 50))


# ============================================================
#  Interfaz de usuario
# ============================================================

st.title("🏦 Central de Deudores BCRA")
st.markdown(
    "Consulta de situación crediticia, histórico y cheques rechazados."
)

# Estado en sesión
if "bcra_cache" not in st.session_state:
    st.session_state.bcra_cache = {}  # {cuit: respuesta}
if "bcra_ultimo" not in st.session_state:
    st.session_state.bcra_ultimo = None  # cuit actualmente mostrado

col_input, col_btn = st.columns([3, 1])
with col_input:
    raw = st.text_input(
        "CUIT / CUIL / CDI",
        placeholder="30-12345678-9",
        key="bcra_input",
    )
with col_btn:
    st.write("")  # alinea verticalmente con el input
    st.write("")
    consultar_click = st.button("Consultar", type="primary", use_container_width=True)

if consultar_click:
    cuit = limpiar_cuit(raw)
    if len(cuit) != 11:
        st.error("El CUIT/CUIL/CDI debe tener 11 dígitos. Ingresá los 11 números (con o sin guiones).")
    else:
        if cuit in st.session_state.bcra_cache:
            st.session_state.bcra_ultimo = cuit
        else:
            with st.spinner("Consultando BCRA..."):
                resp = consultar_bcra(cuit)
            st.session_state.bcra_cache[cuit] = resp
            st.session_state.bcra_ultimo = cuit

# === Render del último resultado ==========================================

cuit_actual = st.session_state.bcra_ultimo
if cuit_actual:
    resp = st.session_state.bcra_cache.get(cuit_actual) or {}

    # Errores duros (timeout / 500)
    for err in resp.get("errores") or []:
        st.error(err)

    denominacion = resp.get("denominacion") or "—"

    # Determinar último período informado
    ultimo_periodo_raw = None
    if resp.get("deudas") and (resp["deudas"].get("periodos") or []):
        ultimo_periodo_raw = resp["deudas"]["periodos"][0].get("periodo")
    elif resp.get("historicas") and (resp["historicas"].get("periodos") or []):
        # En históricas el orden puede no ser garantizado; tomamos máximo
        per_list = resp["historicas"].get("periodos") or []
        if per_list:
            ultimo_periodo_raw = max(
                (p.get("periodo") for p in per_list if p.get("periodo")),
                key=periodo_sort_key,
                default=None,
            )
    ultimo_periodo_txt = formatear_periodo(ultimo_periodo_raw) if ultimo_periodo_raw else "—"

    st.divider()

    st.markdown(f"### CUIT: {formatear_cuit(cuit_actual)} — {denominacion}")
    st.caption(f"Último período informado: {ultimo_periodo_txt}")

    st.info(
        "Situación **'Normal'** significa que el deudor está al día. "
        "**NO implica mora.** La deuda incluye consumos con tarjeta de crédito."
    )

    # --- Deudas actuales -------------------------------------------------
    st.subheader("Deudas Actuales")
    df_deudas = deudas_actuales_df(resp.get("deudas"))
    if resp.get("deudas_404"):
        st.warning(
            f"No se encontraron registros para el CUIT {formatear_cuit(cuit_actual)}. "
            "Verificá que esté bien escrito. Esto no necesariamente significa que no tenga deudas."
        )
    if df_deudas.empty and not resp.get("deudas_404"):
        st.info("Sin deudas informadas en el período actual.")
    elif not df_deudas.empty:
        df_display = df_deudas.copy()
        df_display["Monto"] = df_display["Monto"].map(formatear_pesos)
        st.dataframe(df_display, use_container_width=True, hide_index=True)

    # --- Histórico --------------------------------------------------------
    st.subheader("Histórico")
    df_hist = historico_largo_df(resp.get("historicas"))
    if resp.get("historicas_404") or df_hist.empty:
        st.info("Sin histórico disponible.")
    else:
        st.plotly_chart(grafico_historico(df_hist), use_container_width=True)
        with st.expander("Ver tabla completa", expanded=False):
            df_h_disp = df_hist[[
                "Período (texto)", "Entidad", "Situación", "Monto",
                "En Revisión", "Proceso Judicial",
            ]].rename(columns={"Período (texto)": "Período"}).copy()
            df_h_disp["Monto"] = df_h_disp["Monto"].map(formatear_pesos)
            st.dataframe(df_h_disp, use_container_width=True, hide_index=True)

    # --- Cheques ----------------------------------------------------------
    st.subheader("Cheques Rechazados")
    df_chq = cheques_df(resp.get("cheques"))
    if df_chq.empty:
        st.success("Sin cheques rechazados informados para este CUIT.")
    else:
        df_chq_disp = df_chq.copy()
        df_chq_disp["Monto"] = df_chq_disp["Monto"].map(formatear_pesos)
        st.dataframe(df_chq_disp, use_container_width=True, hide_index=True)

    # --- Descarga Excel ---------------------------------------------------
    st.divider()
    try:
        xlsx_bytes = generar_excel(
            cuit_actual, denominacion, df_deudas, df_hist, df_chq,
            ultimo_periodo_txt,
        )
        fecha_archivo = datetime.now().strftime("%Y%m%d")
        st.download_button(
            label="⬇️ Descargar informe Excel",
            data=xlsx_bytes,
            file_name=f"Informe_BCRA_{cuit_actual}_{fecha_archivo}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
        )
    except Exception as exc:
        st.error(f"No se pudo generar el Excel: {exc}")
