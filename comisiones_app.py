"""
comisiones_app.py — App de Streamlit para Liquidación de Comisiones.

Entry point separado del dashboard principal (app.py). Se deploya en
Streamlit Cloud como un segundo app del mismo repo: misma codebase,
URL distinta, secrets propios. Reutiliza `api_loader.py`,
`vendedores.py`, `theme.py` y la lógica de cómputo de `commissions.py`.

Auth: 1 password adicional (`comisiones_password` en secrets).
Persistencia del histórico: Google Sheet (módulo `gsheets.py`).

Flujo:
  1. Login con password.
  2. Selector de mes (default mes anterior cerrado).
  3. Botón "Calcular comisiones" → pull API + cálculo + tabla resultado.
  4. Sección de casos especiales (cobranzas sin asignar, vendedores
     excluidos, etc) en un expander.
  5. Descargar liquidación en xlsx.
  6. Guardar en histórico (gate explícito anti-duplicado).
  7. Sección "Bono trimestral": al cierre de cada trimestre, Cat A/B
     por pilar y el monto del bono, leyendo los 3 meses del histórico.
  8. Tab "Histórico" con la tabla acumulada del Sheet.
"""

from __future__ import annotations

import hmac
from calendar import monthrange
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

import api_loader
import comisiones_ajuste
import comisiones_asignacion
import comisiones_bono
import comisiones_data
import commissions
import gsheets
import theme
import vendedores


# =====================================================================
# Page config + theme
# =====================================================================

st.set_page_config(
    page_title="Liquidación de Comisiones — GSU",
    page_icon="💰",
    layout="wide",
    initial_sidebar_state="expanded",
)
theme.apply_theme()

# Override local de botones del CUERPO PRINCIPAL: naranja (ACCENT) y
# compactos. Excluye la sidebar (`[data-testid="stSidebar"]`), que
# mantiene el estilo INK oscuro del theme.
st.markdown(
    """
    <style>
    [data-testid="stMain"] .stButton > button,
    [data-testid="stMain"] .stDownloadButton > button,
    [data-testid="stMain"] [data-testid="stFormSubmitButton"] > button {
        background-color: #C8552F !important;
        color: #FFFFFF !important;
        border-color: #C8552F !important;
        padding: 0.2rem 0.7rem !important;
        font-size: 0.72rem !important;
        letter-spacing: 0.03em;
    }
    [data-testid="stMain"] .stButton > button:hover,
    [data-testid="stMain"] .stDownloadButton > button:hover,
    [data-testid="stMain"] [data-testid="stFormSubmitButton"] > button:hover {
        background-color: #A8451F !important;
        border-color: #A8451F !important;
        color: #FFFFFF !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# =====================================================================
# Auth gate
# =====================================================================

def _check_password() -> bool:
    """Login con `comisiones_password` (distinto del dashboard principal).

    Usa `auth_comisiones` como key de session_state — separada de
    `authenticated` del dashboard, así si alguien tiene las dos apps
    abiertas no se confunden.
    """
    if st.session_state.get("auth_comisiones", False):
        return True

    left, center, right = st.columns([1, 2, 1])
    with center:
        st.markdown(
            "<h1 style='margin-bottom:0.25rem;'>Liquidación de Comisiones</h1>",
            unsafe_allow_html=True,
        )
        st.caption(
            "Cálculo mensual de comisiones para los vendedores de GSU. "
            "Acceso restringido."
        )
        with st.form("login_comisiones", clear_on_submit=False):
            pwd = st.text_input(
                "Contraseña",
                type="password",
                autocomplete="current-password",
                placeholder="••••••••",
            )
            submit = st.form_submit_button("Ingresar", use_container_width=True)
        if submit:
            stored = st.secrets.get("comisiones_password")
            if stored is None:
                st.error(
                    "La contraseña no está configurada en secrets. "
                    "Avisar a Mariano."
                )
                return False
            if hmac.compare_digest(stored, pwd):
                st.session_state.auth_comisiones = True
                st.rerun()
            else:
                st.error("Contraseña incorrecta.")
    return False


if not _check_password():
    st.stop()


# =====================================================================
# Helpers de período
# =====================================================================

MESES_ES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]


def _mes_anterior(today: date) -> tuple[int, int]:
    if today.month == 1:
        return today.year - 1, 12
    return today.year, today.month - 1


def _opciones_meses(n: int = 12, hoy: date | None = None) -> list[tuple[int, int]]:
    """Lista de (year, month) terminada en mes anterior al actual,
    going hacia atrás `n` meses. Mes anterior primero (default a
    seleccionar)."""
    if hoy is None:
        hoy = date.today()
    y, m = _mes_anterior(hoy)
    out = []
    for _ in range(n):
        out.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return out


def _label_mes(y: int, m: int) -> str:
    return f"{MESES_ES[m - 1]} {y}"


def _rango_mes(y: int, m: int) -> tuple[str, str]:
    """ISO YYYY-MM-DD del primer y último día del mes."""
    inicio = date(y, m, 1)
    ultimo = monthrange(y, m)[1]
    fin = date(y, m, ultimo)
    return inicio.isoformat(), fin.isoformat()


def _periodo_anterior(y: int, m: int) -> tuple[int, int]:
    """(y-1, m-1) calendario, cruzando año si corresponde."""
    if m == 1:
        return y - 1, 12
    return y, m - 1


# =====================================================================
# Caches
# =====================================================================

@st.cache_resource
def _api_session():
    return api_loader.obtener_token(
        st.secrets["contabilium_client_id"],
        st.secrets["contabilium_client_secret"],
    )


@st.cache_data(
    ttl=3600,
    show_spinner="Sincronizando con Contabilium...",
    hash_funcs={api_loader.ApiSession: lambda _: None},
)
def _calcular_periodo(fecha_desde: str, fecha_hasta: str):
    """Pullea clientes + ventas + cobranzas y calcula comisiones.

    Cacheado por (fecha_desde, fecha_hasta) — recalcular el mismo
    período no vuelve a pegar a la API por 1 hora.

    Retorna dict con: resumen, ventas, cobranzas, mapa_clientes
    (este último necesario para el ajuste retroactivo del caller).
    """
    session = _api_session()
    session, mapa, valid_vendors = comisiones_data.cargar_clientes_para_comisiones(session)
    # IDs de órdenes facturadas via API masiva (canceladas pero con
    # factura emitida vinculada vía RefExterna). Se cuentan como
    # ventas válidas aunque su estado en Contabilium sea Cancelada.
    # Ver sesión 2026-05-13: pivot a RefExterna para no perder
    # comisiones de órdenes que el facturador cancela para liberar
    # StockReservado del bug Contabilium.
    session, ids_facturadas = comisiones_data.cargar_ids_ordenes_facturadas_via_api(
        session, fecha_desde, fecha_hasta
    )
    session, ventas = comisiones_data.cargar_ventas_desde_api(
        session, fecha_desde, fecha_hasta, valid_vendors,
        ids_facturadas_via_api=ids_facturadas,
    )
    session, cobranzas = comisiones_data.cargar_cobranzas_desde_api(
        session, fecha_desde, fecha_hasta, mapa
    )
    resumen = commissions.compute_commissions(ventas, cobranzas)
    return {
        "resumen": resumen,
        "ventas": ventas,
        "cobranzas": cobranzas,
        "mapa_clientes": mapa,
    }


@st.cache_data(
    ttl=3600,
    show_spinner="Calculando ajuste retroactivo del mes anterior...",
    hash_funcs={api_loader.ApiSession: lambda _: None},
)
def _pull_cobranzas_api_raw(fecha_desde: str, fecha_hasta: str) -> list[dict]:
    """Pull "crudo" de cobranzas (items API sin agrupar) para usar en
    el cálculo del ajuste retroactivo. Cacheado independiente del
    cálculo principal porque se usa desde el caller del ajuste."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from datetime import date as _date, timedelta

    session = _api_session()
    session = api_loader._refrescar_si_expirado(session)
    fd = _date.fromisoformat(fecha_desde)
    fh = _date.fromisoformat(fecha_hasta)
    fechas = [(fd + timedelta(days=i)).isoformat() for i in range((fh - fd).days + 1)]

    items: list[dict] = []
    session_snap = session

    def _fetch(fecha):
        path = f"/api/cobranzas/search?fechaDesde={fecha}&fechaHasta={fecha}&count=50"
        _, payload = api_loader.api_get(session_snap, path)
        dia_items = payload.get("Items", []) or []
        if len(dia_items) >= 50:
            raise api_loader.ApiError(
                f"El día {fecha} tiene {len(dia_items)} cobranzas (cap del servidor)."
            )
        return dia_items

    with ThreadPoolExecutor(max_workers=10) as exe:
        futures = [exe.submit(_fetch, f) for f in fechas]
        for fut in as_completed(futures):
            items.extend(fut.result())
    return items


@st.cache_data(ttl=300, show_spinner="Leyendo histórico...")
def _read_historico_cached():
    return gsheets.read_historico(dict(st.secrets["gsheets"]))


# =====================================================================
# Sidebar
# =====================================================================

with st.sidebar:
    st.header("Período")
    opciones = _opciones_meses(12)
    sel_idx = st.selectbox(
        "Mes a liquidar",
        options=range(len(opciones)),
        format_func=lambda i: _label_mes(*opciones[i]),
        index=0,
        key="mes_idx",
    )
    sel_y, sel_m = opciones[sel_idx]
    fecha_desde, fecha_hasta = _rango_mes(sel_y, sel_m)
    periodo_label = f"{sel_y}-{sel_m:02d}"
    st.caption(f"Rango: {fecha_desde} → {fecha_hasta}")

    st.divider()
    if st.button("Forzar recálculo (bypass caché)", use_container_width=True):
        _calcular_periodo.clear()
        _read_historico_cached.clear()
        st.session_state.pop("resultado", None)
        st.rerun()

    st.divider()
    if st.button("Cerrar sesión", use_container_width=True):
        st.session_state.pop("auth_comisiones", None)
        st.rerun()


# =====================================================================
# Main
# =====================================================================

st.title(f"Liquidación de Comisiones — {_label_mes(sel_y, sel_m)}")

# Navegación por secciones con `st.segmented_control` (no `st.tabs`): st.tabs
# renderiza el contenido de todas las tabs y durante los reruns se ve apilado
# (contenido de una sección aparece en otra). Con selector + `if` solo se
# renderiza la sección activa. Ver feedback_streamlit_tabs_derrame.
_SECCIONES = ["Calcular", "Bono trimestral", "Histórico"]
seccion = st.segmented_control(
    "Sección", _SECCIONES, default=_SECCIONES[0],
    key="com_seccion", label_visibility="collapsed")
if not seccion:
    seccion = _SECCIONES[0]
st.write("")


# ---------------------------------------------------------------------
# SECCIÓN CALCULAR
# ---------------------------------------------------------------------

if seccion == _SECCIONES[0]:
    _btn_col, _ = st.columns([1, 3])
    with _btn_col:
        _do_calcular = st.button(
            "Calcular comisiones",
            use_container_width=True,
            key="btn_calcular",
        )
    if _do_calcular:
        try:
            resultado = _calcular_periodo(fecha_desde, fecha_hasta)

            # ----- Ajuste retroactivo del mes anterior (M-1) -----
            ajuste = None
            ajuste_msg = None
            prev_y, prev_m = _periodo_anterior(sel_y, sel_m)
            prev_label = f"{prev_y}-{prev_m:02d}"
            try:
                if gsheets.periodo_existe_en_historico(
                    dict(st.secrets["gsheets"]), prev_label
                ):
                    prev_desde, prev_hasta = _rango_mes(prev_y, prev_m)
                    prev_api_items = _pull_cobranzas_api_raw(
                        prev_desde, prev_hasta
                    )
                    prev_sheet_df = gsheets.read_cobranzas_periodo(
                        dict(st.secrets["gsheets"]), prev_label
                    )
                    diferencias = comisiones_ajuste.detectar_diferencias(
                        prev_api_items, prev_sheet_df
                    )
                    api_total = sum(
                        api_loader.parse_monto_uy(it.get("ImporteTotal"))
                        for it in prev_api_items
                    )
                    sheet_total = (
                        float(prev_sheet_df["importe"].sum())
                        if not prev_sheet_df.empty else 0.0
                    )
                    ajuste = comisiones_ajuste.calcular_ajuste(
                        diferencias,
                        resultado["mapa_clientes"],
                        cobranzas_api_total=api_total,
                        cobranzas_sheet_total=sheet_total,
                        # Base de M-1 tal como se liquidó: define en qué
                        # tramo cae el ajuste (v1.2 es por tramos, no 3% plano).
                        base_cobranzas_por_vendedor=(
                            comisiones_ajuste.base_cobranzas_desde_sheet(
                                prev_sheet_df
                            )
                        ),
                    )
                else:
                    ajuste_msg = (
                        f"Sin ajuste retroactivo: el período **{prev_label}** "
                        f"no está en el histórico. Si querés sembrarlo desde el "
                        f"xlsx legacy, corré "
                        f"`python3 sembrar_historico_desde_xlsx.py --periodo {prev_label}`."
                    )
            except (gsheets.GsheetsError, api_loader.ApiError) as e:
                ajuste_msg = (
                    f"⚠️ No se pudo calcular el ajuste retroactivo "
                    f"de {prev_label}: {e}. "
                    f"El cálculo del mes corriente sigue siendo válido."
                )

            # ----- Asignaciones manuales guardadas de este período -----
            # Si el período ya se guardó con cobranzas Sin asignar asignadas
            # a mano, se precargan: recalcular y sobreescribir sin ellas
            # guardaría un número menor al que se pagó. Si no se pueden leer,
            # se bloquea el guardado (borraría las que hay).
            asig, asig_problemas, asig_error = {}, [], None
            try:
                guardadas = gsheets.read_asignaciones_manuales(
                    dict(st.secrets["gsheets"]), periodo_label
                )
                asig, asig_problemas = comisiones_asignacion.conciliar_guardadas(
                    resultado["cobranzas"], guardadas,
                    comisiones_asignacion.vendedores_asignables(
                        resultado["mapa_clientes"]
                    ),
                )
            except Exception as e:  # noqa: BLE001 — se muestra y bloquea guardar
                asig_error = str(e)

            # Si en esta sesión ya se aplicaron asignaciones a este período y
            # todavía no se guardaron, volver a Calcular no las pierde: se
            # conservan las que siguen siendo Sin asignar con el mismo vendedor
            # asignable (la elección en pantalla manda sobre lo guardado).
            asig_editadas = False
            _prev_res = st.session_state.get("resultado")
            if (
                _prev_res
                and _prev_res.get("periodo_label") == periodo_label
                and _prev_res.get("asignaciones_editadas")
            ):
                _hoy = {
                    str(h[2])
                    for h in resultado["cobranzas"]["huerfanas_sin_asignar"]
                }
                _validos = set(
                    comisiones_asignacion.vendedores_asignables(
                        resultado["mapa_clientes"]
                    )
                )
                asig = {
                    n: v
                    for n, v in (_prev_res.get("asignaciones") or {}).items()
                    if n in _hoy and v in _validos
                }
                asig_editadas = True

            st.session_state["resultado"] = {
                **resultado,
                "periodo_label": periodo_label,
                "ajuste": ajuste,
                "ajuste_msg": ajuste_msg,
                "prev_label": prev_label,
                "asignaciones": asig,
                "asignaciones_problemas": asig_problemas,
                "asignaciones_error": asig_error,
                "asignaciones_editadas": asig_editadas,
                "calc_id": datetime.now().isoformat(),
            }
        except Exception as e:  # noqa: BLE001 — visibilidad de errores
            st.error(f"Error al calcular: {e}")
            st.session_state.pop("resultado", None)

    res = st.session_state.get("resultado")
    if res is None:
        st.info("Tocá **Calcular comisiones** para sincronizar el período.")
    elif res["periodo_label"] != periodo_label:
        st.warning(
            f"El resultado en pantalla es del período "
            f"**{res['periodo_label']}**, pero seleccionaste "
            f"**{periodo_label}**. Tocá Calcular para refrescar."
        )
    else:
        # ---------- Asignaciones manuales (Sin asignar → vendedor) ----------
        # Único punto donde se aplican: de acá para abajo KPIs, tabla, ajuste,
        # xlsx y guardado ven las cobranzas y el resumen YA asignados.
        ventas = res["ventas"]
        cobranzas_orig = res["cobranzas"]
        asignables = comisiones_asignacion.vendedores_asignables(
            res["mapa_clientes"]
        )
        asignaciones = res.get("asignaciones") or {}
        if asignaciones:
            try:
                cobranzas = comisiones_asignacion.aplicar_asignaciones(
                    cobranzas_orig, asignaciones, asignables
                )
            except ValueError as e:
                st.error(
                    f"No se pudieron aplicar las asignaciones manuales: {e} "
                    "Tocá **Calcular comisiones** de nuevo."
                )
                st.stop()
            resumen = commissions.compute_commissions(ventas, cobranzas)
        else:
            cobranzas = cobranzas_orig
            resumen = res["resumen"]
        filas_asignadas = comisiones_asignacion.asignaciones_aplicadas(cobranzas)

        if res.get("asignaciones_error"):
            st.error(
                "No se pudieron leer las asignaciones manuales guardadas de "
                f"este período ({res['asignaciones_error']}). El guardado en "
                "histórico queda bloqueado para no borrarlas. Tocá **Calcular "
                "comisiones** de nuevo."
            )
        if res.get("asignaciones_problemas"):
            st.warning(
                "Hay asignaciones manuales guardadas que **no se aplicaron**:\n\n"
                + "\n".join(
                    f"- {p['numero']} → "
                    f"{vendedores.nombre_por_email(p['vendedor'])} "
                    f"(${p['importe_guardado']:,.2f}): {p['motivo']}"
                    for p in res["asignaciones_problemas"]
                )
            )
        if filas_asignadas:
            st.info(
                "**Cobranzas Sin asignar asignadas a mano** (ya incluidas en "
                "los números de abajo):\n\n"
                + "\n".join(
                    f"- {f['numero']} · {f['razon_social']} · "
                    f"${f['importe']:,.2f} → "
                    f"**{vendedores.nombre_por_email(f['vendedor'])}**"
                    for f in filas_asignadas
                ),
                icon="✍️",
            )

        # ---------- KPIs ----------
        ajuste = res.get("ajuste")
        ajuste_msg = res.get("ajuste_msg")
        prev_label = res.get("prev_label", "")

        # Si hay ajuste, mergear con merge_commissions_with_adjustment
        # del legacy — ya soporta esa operación. Devuelve un resumen
        # extendido con ajuste_aplicado y comision_neta_con_ajuste.
        if ajuste is not None:
            resumen_eff = commissions.merge_commissions_with_adjustment(
                resumen, ajuste
            )
        else:
            resumen_eff = resumen

        total_neto_normal = sum(int(r["comision_neta"]) for r in resumen)
        total_ventas_brutas = sum(float(r["ventas_brutas"]) for r in resumen)
        total_cobranzas = sum(float(r["cobranzas"]) for r in resumen)
        n_con_comision = sum(1 for r in resumen if r["comision_neta"] > 0)

        if ajuste is not None:
            total_ajuste = sum(
                float(r.get("ajuste_aplicado", 0.0)) for r in resumen_eff
            )
            total_final = sum(
                int(r.get("comision_neta_con_ajuste", r["comision_neta"]))
                for r in resumen_eff
            )
            # Fila 1: tres KPIs anchos para que las cifras grandes
            # entren completas (no se trunquen con "...").
            r1a, r1b, r1c = st.columns(3)
            r1a.metric(
                "Ventas brutas (UYU, c/IVA)",
                f"{total_ventas_brutas:,.0f}",
                help="Órdenes de venta del período, CON IVA, de vendedores comisionables. NO es comparable con 'Ventas del mes' del dashboard de Contabilium: ese número es facturación SIN IVA y ya tiene restadas las notas de crédito (el descuento del 10% por pago). La comisión se paga sobre lo vendido, no sobre lo facturado neto de descuentos.",
            )
            r1b.metric("Cobranzas (UYU)", f"{total_cobranzas:,.0f}")
            r1c.metric("Comisión del mes (UYU)", f"{total_neto_normal:,.0f}")

            # Fila 2: ajuste retroactivo y total a pagar.
            r2a, r2b = st.columns(2)
            r2a.metric(
                f"Ajuste {prev_label} (UYU)",
                f"{total_ajuste:,.0f}",
                help="Comisión que le habría correspondido en M-1 por "
                     "las cobranzas que entraron tarde, según el tramo en "
                     "que quedó ese mes (0% hasta $700.000, 3% hasta $1,5M, "
                     "4% sobre el excedente). Ajustes negativos quedan en "
                     "alerta, no se descuentan.",
            )
            r2b.metric(
                "TOTAL a pagar (UYU)",
                f"{total_final:,.0f}",
                delta=(
                    f"+{total_ajuste:,.0f} por ajuste"
                    if total_ajuste > 0 else None
                ),
                delta_color="off",
            )

            # La explicación del ajuste va acá, a la vista, no dentro de un
            # expander: RRHH la necesita todos los meses que haya ajuste, y
            # es la pregunta que llega apenas el vendedor mira el recibo.
            st.info(comisiones_ajuste.EXPLICACION_AJUSTE, icon="💬")
            _cruces = comisiones_ajuste.cruces_de_escalon(ajuste)
            if _cruces:
                _txt = {
                    "cruza_umbral": (
                        "cruzó los $700.000 con las tardías → comisiona solo "
                        "la parte que pasó esa línea, no todo lo que entró"
                    ),
                    "cruza_tier_alto": (
                        "cruzó el $1.500.000 → esa parte va al 4%, no al 3%"
                    ),
                    "sigue_bajo_umbral": (
                        "sigue abajo de $700.000 aun con las tardías → su "
                        "ajuste es cero"
                    ),
                }
                st.markdown(
                    "**A quién hay que explicárselo este mes**\n\n"
                    + "\n".join(
                        f"- **{vendedores.nombre_por_email(c['vendedor'])}** "
                        f"(${c['base']:,.0f} → ${c['final']:,.0f}): "
                        f"{_txt[c['tipo']]}"
                        for c in _cruces
                    )
                )
            else:
                st.caption(
                    "Este mes nadie se movió de escalón con el ajuste: todos "
                    "quedaron dentro del mismo tramo, así que el ajuste es el "
                    "3% parejo sobre lo que entró tarde."
                )
        else:
            r1a, r1b, r1c = st.columns(3)
            r1a.metric(
                "Ventas brutas (UYU, c/IVA)",
                f"{total_ventas_brutas:,.0f}",
                help="Órdenes de venta del período, CON IVA, de vendedores comisionables. NO es comparable con 'Ventas del mes' del dashboard de Contabilium: ese número es facturación SIN IVA y ya tiene restadas las notas de crédito (el descuento del 10% por pago). La comisión se paga sobre lo vendido, no sobre lo facturado neto de descuentos.",
            )
            r1b.metric("Cobranzas (UYU)", f"{total_cobranzas:,.0f}")
            r1c.metric(
                "TOTAL a pagar (UYU)",
                f"{total_neto_normal:,.0f}",
                help=f"{n_con_comision} vendedor(es) con comisión.",
            )
            if ajuste_msg:
                st.caption(ajuste_msg)

        # ---------- Tabla de resumen ----------
        st.markdown("### Detalle por vendedor")
        st.caption(
            "Fórmula **v1.2** (vigente desde julio 2026): comisión por "
            "**tramos** sobre el excedente del piso. El **sueldo fijo** es "
            "informativo (se paga en la liquidación general). El **bono "
            "trimestral** se calcula aparte al cierre del trimestre."
        )
        df = pd.DataFrame(resumen_eff)
        # Comisión efectiva del mes (con ajuste retro si aplica) y
        # compensación total = sueldo fijo (informativo, se paga en la
        # liquidación general) + esa comisión.
        if ajuste is not None and "comision_neta_con_ajuste" in df.columns:
            _com_efectiva = df["comision_neta_con_ajuste"].astype(float)
        else:
            _com_efectiva = df["comision_neta"].astype(float)
        _fijo = df["sueldo_fijo"].astype(float) if "sueldo_fijo" in df.columns else 0.0
        df["compensacion_total"] = _fijo + _com_efectiva

        if ajuste is not None:
            cols_display = [
                "vendedor", "ventas_brutas", "ventas_netas",
                "cobranzas", "comision_venta", "comision_cobranza",
                "comision_bruta", "comision_neta",
                "ajuste_aplicado", "comision_neta_con_ajuste",
            ]
            sort_col = "comision_neta_con_ajuste"
        else:
            cols_display = [
                "vendedor", "ventas_brutas", "ventas_netas",
                "cobranzas", "comision_venta", "comision_cobranza",
                "comision_bruta", "comision_neta",
            ]
            sort_col = "comision_neta"

        cols_display += ["sueldo_fijo", "compensacion_total"]

        df_display = df[cols_display].copy()
        df_display = df_display.sort_values(sort_col, ascending=False)
        fmt_dict = {
            "ventas_brutas": "{:,.2f}",
            "ventas_netas": "{:,.2f}",
            "cobranzas": "{:,.2f}",
            "comision_venta": "{:,.2f}",
            "comision_cobranza": "{:,.2f}",
            "comision_bruta": "{:,.2f}",
            "comision_neta": "{:,.0f}",
            "sueldo_fijo": "{:,.0f}",
            "compensacion_total": "{:,.0f}",
        }
        col_config = {
            "vendedor": st.column_config.TextColumn("Vendedor"),
            "ventas_brutas": st.column_config.NumberColumn(
                "Ventas brutas",
                help="Órdenes de venta del período, con IVA.",
            ),
            "ventas_netas": st.column_config.NumberColumn("Ventas netas"),
            "cobranzas": st.column_config.NumberColumn("Cobranzas"),
            "comision_venta": st.column_config.NumberColumn(
                "Com. venta",
                help="Por tramos sobre la venta neta (sin IVA): 0% hasta "
                     "$600.000, 2,35% de ahí a $1,5M, 5% sobre el excedente "
                     "de $1,5M.",
            ),
            "comision_cobranza": st.column_config.NumberColumn(
                "Com. cobranza",
                help="Por tramos sobre la cobranza: 0% hasta $700.000, 3% de "
                     "ahí a $1,5M, 4% sobre el excedente de $1,5M.",
            ),
            "comision_bruta": st.column_config.NumberColumn("Bruta"),
            "comision_neta": st.column_config.NumberColumn(
                "Comisión del mes",
                help="Comisión del período (venta + cobranza), sin ajuste "
                     "retroactivo.",
            ),
            "sueldo_fijo": st.column_config.NumberColumn(
                "Sueldo fijo",
                help="Informativo: se paga en la liquidación general de RRHH, "
                     "no en esta planilla. $49.855 (mínimo nacional).",
            ),
            "compensacion_total": st.column_config.NumberColumn(
                "Compensación total",
                help="Sueldo fijo + comisión del mes (con ajuste retro si "
                     "aplica). Foto de lo que se lleva el vendedor.",
            ),
        }
        if ajuste is not None:
            fmt_dict["ajuste_aplicado"] = "{:,.2f}"
            fmt_dict["comision_neta_con_ajuste"] = "{:,.0f}"
            col_config["ajuste_aplicado"] = st.column_config.NumberColumn(
                f"Ajuste {prev_label}",
                help="Comisión por cobranzas tardías de M-1 (3%). "
                     "Solo positivos se suman; negativos quedan en alerta.",
            )
            col_config["comision_neta_con_ajuste"] = st.column_config.NumberColumn(
                "TOTAL a pagar",
                help="Comisión del mes + ajuste positivo.",
            )

        st.dataframe(
            df_display.style.format(fmt_dict),
            use_container_width=True,
            hide_index=True,
            column_config=col_config,
        )

        # ---------- Casos especiales ----------
        with st.expander("Casos especiales (auditar antes de guardar)"):
            # Ventas excluidas
            excl = ventas["excluidas"]
            st.markdown("**Ventas excluidas del cálculo**")
            st.write(f"- Por vendedor OP* (Jesica/Valeria): {excl['vendedor_op']}")
            st.write(f"- Por estado Cancelada: {excl['cancelada']}")
            st.write(
                f"- Por vendedor sin clientes vinculados: {excl['vendedor_invalido']}"
            )
            bruto_inv = ventas.get("bruto_excluido_invalido", {})
            if bruto_inv:
                st.markdown("Detalle del bruto excluido por vendedor inválido:")
                for v, m in bruto_inv.items():
                    st.write(f"  - `{v}`: ${m:,.2f}")

            # Cobranzas huérfanas (se listan TODAS las del período, también
            # las ya asignadas, para poder cambiar o deshacer la asignación).
            huer = cobranzas_orig["huerfanas_sin_asignar"]
            n_quedan = len(cobranzas["huerfanas_sin_asignar"])
            st.markdown(
                f"**Cobranzas con RUT inexistente → Sin asignar, no comisionan "
                f"({n_quedan})**"
                + (
                    f" · {len(huer) - n_quedan} asignada(s) a mano"
                    if len(huer) != n_quedan else ""
                )
            )
            if huer:
                # Etiqueta legible → email (clave real de por_vend). Si dos
                # emails dieran el mismo nombre, se usa el email.
                _nombres = [vendedores.nombre_por_email(v) for v in asignables]
                _label_a_email = {
                    (n if _nombres.count(n) == 1 else v): v
                    for n, v in zip(_nombres, asignables)
                }
                _email_a_label = {v: k for k, v in _label_a_email.items()}
                _sa = commissions.SIN_ASIGNAR
                df_huer = pd.DataFrame(
                    huer,
                    columns=["RUT", "Razón social", "Número", "Importe", "Fecha"],
                )
                df_huer["Número"] = df_huer["Número"].astype(str)
                df_huer["Asignar a"] = [
                    _email_a_label.get(asignaciones.get(n, ""), _sa)
                    for n in df_huer["Número"]
                ]
                st.caption(
                    "Opcional: elegí un vendedor en **Asignar a** y tocá "
                    "**Aplicar asignaciones**. La cobranza pasa a su cobranza "
                    "del mes y se recalcula su comisión por tramos. Queda "
                    "registrada al **Guardar en histórico**."
                )
                with st.form(f"form_asig_{res.get('calc_id', '')}"):
                    df_edit = st.data_editor(
                        df_huer,
                        use_container_width=True,
                        hide_index=True,
                        disabled=["RUT", "Razón social", "Número", "Importe", "Fecha"],
                        column_config={
                            "Importe": st.column_config.NumberColumn(
                                "Importe", format="localized"
                            ),
                            "Asignar a": st.column_config.SelectboxColumn(
                                "Asignar a",
                                options=[_sa] + list(_label_a_email),
                                required=True,
                            ),
                        },
                        key=f"ed_asig_{res.get('calc_id', '')}",
                    )
                    _aplicar = st.form_submit_button("Aplicar asignaciones")
                if _aplicar:
                    nuevas = {
                        str(r["Número"]): _label_a_email[r["Asignar a"]]
                        for _, r in df_edit.iterrows()
                        if r["Asignar a"] in _label_a_email
                    }
                    st.session_state["resultado"]["asignaciones"] = nuevas
                    st.session_state["resultado"]["asignaciones_editadas"] = True
                    st.rerun()

            # Cobranzas descartadas
            desc = cobranzas["descartadas_sin_vendedor"]
            st.markdown(
                f"**Cobranzas descartadas (cliente sin vendedor asignado) "
                f"({len(desc)})**"
            )
            if desc:
                df_desc = pd.DataFrame(
                    desc, columns=["RUT", "Razón social", "Número", "Importe"]
                )
                st.dataframe(
                    df_desc.style.format({"Importe": "{:,.2f}"}),
                    use_container_width=True,
                    hide_index=True,
                )

            # Monedas no UYU
            mon_v = ventas.get("monedas_no_uyu", [])
            mon_c = cobranzas.get("monedas_no_uyu", [])
            if mon_v or mon_c:
                st.markdown("**⚠️ Operaciones con moneda distinta de UYU**")
                for nro, mon in mon_v:
                    st.write(f"- Venta {nro}: moneda={mon}")
                for nro, mon in mon_c:
                    st.write(f"- Cobranza {nro}: moneda={mon}")

        # ---------- Ajuste retroactivo (solo si aplica) ----------
        if ajuste is not None:
            n_tar = len([c for c in ajuste["cambios"] if c["tipo"].startswith("tardía")])
            n_anu = len([c for c in ajuste["cambios"] if c["tipo"] == "anulada"])
            n_mod = len([c for c in ajuste["cambios"] if c["tipo"] == "modificada"])

            # Banner si hay anuladas (alerta)
            if ajuste.get("vendedores_con_ajuste_negativo"):
                negativos = ajuste["vendedores_con_ajuste_negativo"]
                lineas = [
                    f"  - {v}: ${m:,.2f}" for v, m in negativos.items()
                ]
                st.warning(
                    f"⚠️ Hay {n_anu} cobranza(s) anulada(s) en {prev_label} "
                    f"(estaban pagadas pero ya no figuran en Contabilium). "
                    f"NO se descuentan del pago, pero **revisá manualmente**:\n\n"
                    + "\n".join(lineas)
                )

            with st.expander(
                f"Ajuste retroactivo de {prev_label} "
                f"({n_tar} tardía/s, {n_anu} anulada/s, {n_mod} modificada/s)"
            ):
                st.caption(
                    f"Cobranzas de **{prev_label}** que cambiaron desde la "
                    f"última liquidación. Total cobranzas en API: "
                    f"${ajuste['total_actualizada']:,.2f} · "
                    f"Total guardado en Sheet: ${ajuste['total_orig']:,.2f} · "
                    f"Delta: ${ajuste['total_actualizada'] - ajuste['total_orig']:+,.2f}"
                )

                if ajuste["cambios"]:
                    df_aj = pd.DataFrame(ajuste["cambios"])
                    st.dataframe(
                        df_aj.style.format({
                            "importe_original": "{:,.2f}",
                            "importe_nuevo": "{:,.2f}",
                            "delta_importe": "{:+,.2f}",
                        }),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.info("Sin cambios — todas las cobranzas de M-1 están al día.")

                # Tardías huérfanas
                hue_tar = ajuste.get("tardias_sin_asignar", [])
                if hue_tar:
                    st.markdown(
                        f"**Tardías sin asignar por RUT inexistente — no "
                        f"comisionan ({len(hue_tar)})**"
                    )
                    df_h = pd.DataFrame(hue_tar)
                    st.dataframe(df_h, use_container_width=True, hide_index=True)

                # Tardías descartadas
                desc_tar = ajuste.get("tardias_descartadas", [])
                if desc_tar:
                    st.markdown(
                        f"**Tardías descartadas (cliente sin vendedor) "
                        f"({len(desc_tar)})**"
                    )
                    df_d = pd.DataFrame(desc_tar)
                    st.dataframe(df_d, use_container_width=True, hide_index=True)
        elif ajuste_msg:
            st.info(ajuste_msg)

        # ---------- Descarga xlsx ----------
        st.divider()
        st.markdown("### Descargar liquidación")
        try:
            # build_xlsx_bytes ya soporta el parámetro `ajuste` (legacy):
            # si está, agrega columnas y una hoja "Ajuste retroactivo".
            xlsx_buf = commissions.build_xlsx_bytes(
                resumen_eff if ajuste is not None else resumen,
                ventas, cobranzas, periodo_label,
                ajuste=ajuste,
            )
            _dl_col, _ = st.columns([1, 3])
            with _dl_col:
                st.download_button(
                    label="Descargar liquidación.xlsx",
                    data=xlsx_buf.getvalue(),
                    file_name=f"liquidacion_{periodo_label}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
        except Exception as e:  # noqa: BLE001
            st.error(f"Error generando xlsx: {e}")

        # ---------- Guardar en histórico ----------
        st.divider()
        st.markdown("### Guardar en histórico")
        st.caption(
            f"Va a agregar **{len(resumen)}** fila(s) al Sheet del período "
            f"**{periodo_label}**. Si el período ya está, hay que activar "
            "la sobreescritura explícitamente para que no duplique."
            + (
                f" Incluye **{len(filas_asignadas)}** cobranza(s) Sin asignar "
                "asignada(s) a mano."
                if filas_asignadas else ""
            )
        )
        col_s1, col_s2, _ = st.columns([1, 1, 2])
        with col_s1:
            sobreescribir = st.checkbox(
                "Sobreescribir si ya existe", value=False, key="sobreescribir"
            )
        with col_s2:
            _do_guardar = st.button(
                "Guardar en histórico",
                key="btn_guardar",
                use_container_width=True,
            )
        if _do_guardar and res.get("asignaciones_error"):
            st.error(
                "No se guardó: no se pudieron leer las asignaciones manuales "
                "guardadas de este período. Tocá **Calcular comisiones** de "
                "nuevo."
            )
        elif _do_guardar:
            # El guardado tarda (2 escrituras al Sheet, y con ajuste además
            # un pull a la API de M-1). Sin feedback visible parece que el
            # botón no hizo nada: st.status muestra en qué paso va.
            _pasos = 3 if ajuste is not None else 2
            # (tipo, mensaje) — se renderiza fuera del status para que no
            # quede escondido cuando el bloque se colapsa al terminar.
            _resultado = None
            with st.status(
                "Guardando en histórico…", expanded=True
            ) as _status:
                try:
                    st.write(
                        f"Paso 1 de {_pasos} · Conectando a Google Sheets…"
                    )
                    secrets_g = dict(st.secrets["gsheets"])

                    # Asignaciones manuales de M-1: se leen ANTES de escribir
                    # nada, porque el paso 3 reescribe el snapshot de M-1 y sin
                    # ellas las borraría. Si falla la lectura, no se escribe.
                    asig_prev_guardadas = []
                    if ajuste is not None:
                        asig_prev_guardadas = gsheets.read_asignaciones_manuales(
                            secrets_g, prev_label
                        )

                    # 1. Guardar agregados en `historico` (con o sin ajuste).
                    # Si hay ajuste, persistimos la comisión total final
                    # (con ajuste positivo aplicado), no la del mes "puro".
                    if ajuste is not None:
                        # Re-mappear resumen_eff para que el campo
                        # "comision_neta" guardado refleje el TOTAL pagado.
                        resumen_para_guardar = []
                        for r in resumen_eff:
                            resumen_para_guardar.append({
                                **r,
                                "comision_neta": r.get(
                                    "comision_neta_con_ajuste", r["comision_neta"]
                                ),
                            })
                    else:
                        resumen_para_guardar = resumen

                    st.write(
                        f"Paso 1 de {_pasos} · Escribiendo "
                        f"{len(resumen_para_guardar)} fila(s) de comisiones "
                        f"en el período {periodo_label}…"
                    )
                    stats = gsheets.write_historico_periodo(
                        secrets_g, periodo_label, resumen_para_guardar,
                        sobreescribir=sobreescribir,
                    )

                    # 2. Guardar cobranzas individuales del mes M.
                    cobranzas_filas = comisiones_ajuste.cobranzas_para_persistir(
                        cobranzas
                    )
                    st.write(
                        f"Paso 2 de {_pasos} · Guardando "
                        f"{len(cobranzas_filas)} cobranza(s) del período…"
                    )
                    stats_c = gsheets.write_cobranzas_periodo(
                        secrets_g, periodo_label, cobranzas_filas
                    )
                    # 2b. Registro de las asignaciones manuales del período
                    # (reemplaza las anteriores; vacío = no queda ninguna).
                    stats_a = gsheets.write_asignaciones_manuales(
                        secrets_g, periodo_label, filas_asignadas,
                        fecha_asignacion=datetime.now(
                            ZoneInfo("America/Montevideo")
                        ).strftime("%Y-%m-%d %H:%M"),
                    )

                    # 3. Si hubo ajuste, actualizar snapshot de M-1 con
                    # las cobranzas API actuales (incluye las tardías),
                    # para que la próxima vez no se re-detecten.
                    cobranzas_prev_filas = []
                    asig_prev_probl = []
                    if ajuste is not None:
                        prev_y_, prev_m_ = _periodo_anterior(sel_y, sel_m)
                        prev_desde_, prev_hasta_ = _rango_mes(prev_y_, prev_m_)
                        # Pull las cobranzas de M-1 con el mapa actual y
                        # asignar reglas (huerfana/descartada/normal),
                        # igual que el cálculo del mes corriente — para
                        # mantener consistencia del Sheet.
                        st.write(
                            f"Paso 3 de {_pasos} · Releyendo cobranzas de "
                            f"{prev_label} desde Contabilium (esto es lo que "
                            "más tarda)…"
                        )
                        session_p = _api_session()
                        session_p, cobr_prev = comisiones_data.cargar_cobranzas_desde_api(
                            session_p, prev_desde_, prev_hasta_,
                            res["mapa_clientes"],
                        )
                        # Re-aplicar las asignaciones manuales de M-1 para que
                        # el snapshot las conserve con su vendedor.
                        asig_prev, asig_prev_probl = (
                            comisiones_asignacion.conciliar_guardadas(
                                cobr_prev, asig_prev_guardadas,
                                comisiones_asignacion.vendedores_asignables(
                                    res["mapa_clientes"]
                                ),
                            )
                        )
                        if asig_prev:
                            cobr_prev = comisiones_asignacion.aplicar_asignaciones(
                                cobr_prev, asig_prev,
                                comisiones_asignacion.vendedores_asignables(
                                    res["mapa_clientes"]
                                ),
                            )
                        cobranzas_prev_filas = comisiones_ajuste.cobranzas_para_persistir(
                            cobr_prev
                        )
                        st.write(
                            f"Paso 3 de {_pasos} · Actualizando snapshot de "
                            f"{prev_label} con {len(cobranzas_prev_filas)} "
                            "cobranza(s)…"
                        )
                        gsheets.write_cobranzas_periodo(
                            secrets_g, prev_label, cobranzas_prev_filas
                        )

                    _read_historico_cached.clear()
                    msg = (
                        f"OK. Período {periodo_label}: agregadas "
                        f"{stats['filas_agregadas']} fila(s), reemplazadas "
                        f"{stats['filas_eliminadas']}. Cobranzas guardadas: "
                        f"{stats_c['filas_agregadas']}. Asignaciones manuales: "
                        f"{stats_a['filas_agregadas']}."
                    )
                    if cobranzas_prev_filas:
                        msg += (
                            f" Snapshot de {prev_label} actualizado con "
                            f"{len(cobranzas_prev_filas)} cobranzas."
                        )
                    if asig_prev_probl:
                        msg += (
                            f" OJO: {len(asig_prev_probl)} asignación(es) "
                            f"manual(es) de {prev_label} no se re-aplicaron al "
                            "snapshot (ya no figuran como Sin asignar o "
                            "cambió el importe): "
                            + ", ".join(p["numero"] for p in asig_prev_probl)
                        )
                    _resultado = ("ok", msg)
                    _status.update(
                        label=f"Guardado en histórico · {periodo_label}",
                        state="complete", expanded=False,
                    )
                except gsheets.PeriodoYaExisteError as e:
                    _resultado = ("warn", str(e))
                    _status.update(
                        label="No se guardó: el período ya existe",
                        state="error", expanded=False,
                    )
                except gsheets.GsheetsError as e:
                    _resultado = ("err", f"Error con Google Sheets: {e}")
                    _status.update(
                        label="Falló el guardado en histórico",
                        state="error", expanded=False,
                    )
            if _resultado is not None:
                _tipo, _texto = _resultado
                if _tipo == "ok":
                    st.success(_texto)
                elif _tipo == "warn":
                    st.warning(_texto)
                else:
                    st.error(_texto)


# ---------------------------------------------------------------------
# SECCIÓN BONO TRIMESTRAL
# ---------------------------------------------------------------------

def _money(x):
    """Formato de pantalla sin el signo $: en markdown dos `$` en la misma
    línea se interpretan como LaTeX y el texto sale en cursiva matemática."""
    return f"{x:,.0f}"


if seccion == _SECCIONES[1]:
    st.markdown("### Bono trimestral")
    st.caption(
        "Se paga una vez por trimestre, junto con la liquidación del último "
        "mes. Lee los 3 meses del histórico — no vuelve a pegarle a la API, "
        "así que usa exactamente los volúmenes con los que se liquidó cada mes."
    )

    try:
        df_hist_b = _read_historico_cached()
    except gsheets.CredencialesError as e:
        st.error(f"Credenciales de Google Sheets mal configuradas: {e}")
        df_hist_b = pd.DataFrame()
    except gsheets.GsheetsError as e:
        st.error(f"Error con Google Sheets: {e}")
        df_hist_b = pd.DataFrame()
    except Exception as e:  # noqa: BLE001
        st.error(f"Error inesperado: {type(e).__name__}: {e}")
        df_hist_b = pd.DataFrame()

    trimestres = comisiones_bono.trimestres_en_historico(df_hist_b)
    if not trimestres:
        st.info(
            "El histórico está vacío. Liquidá y guardá los meses del "
            "trimestre y volvé acá."
        )
    else:
        # Default: el trimestre más reciente que tenga los 3 meses. Si
        # ninguno está completo, el más reciente — y el gate avisa cuál falta.
        # Default: el trimestre más reciente que (a) genere bono y (b) tenga
        # los 3 meses. Nunca uno anterior a la vigencia de la v1.2 — arrancar
        # parado en un trimestre que no se paga invita a pagarlo.
        con_bono = [t for t in trimestres
                    if comisiones_bono.trimestre_genera_bono(*t)]
        completos = [
            t for t in con_bono
            if not comisiones_bono.periodos_faltantes(
                df_hist_b, comisiones_bono.periodos_del_trimestre(*t))
        ]
        default_t = (completos or con_bono or trimestres)[0]
        col_t, col_r = st.columns([1, 2])
        with col_t:
            anio_q = st.selectbox(
                "Trimestre",
                options=trimestres,
                index=trimestres.index(default_t),
                format_func=lambda t: comisiones_bono.label_trimestre(*t),
                key="bono_trimestre",
            )
        periodos_q = comisiones_bono.periodos_del_trimestre(*anio_q)
        faltantes = comisiones_bono.periodos_faltantes(df_hist_b, periodos_q)

        simular_previgencia = False
        if not comisiones_bono.trimestre_genera_bono(*anio_q):
            pa, pq = comisiones_bono.PRIMER_TRIMESTRE_CON_BONO
            st.error(
                f"**{comisiones_bono.label_trimestre(*anio_q)} no genera "
                f"bono.** El bono trimestral nació con la fórmula v1.2, "
                f"vigente desde la liquidación de julio 2026: el primer "
                f"trimestre que se paga es "
                f"**{comisiones_bono.label_trimestre(pa, pq)}**. "
                f"Lo de antes se liquidó con el esquema viejo y el pasado no "
                f"se recalcula."
            )
            simular_previgencia = st.checkbox(
                "Ver igual, como simulación (NO se paga)",
                value=False, key="bono_simular",
            )
            if not simular_previgencia:
                st.stop()
            st.caption(
                "⚠️ Simulación de un trimestre previo a la vigencia. Los "
                "números de abajo no corresponden a ningún pago."
            )

        if faltantes:
            # Gate duro. Un mes leído como 0 le borraría la Cat A a todos
            # sin decir por qué — eso no se muestra "a modo informativo".
            st.warning(
                f"**No se puede calcular el bono de "
                f"{comisiones_bono.label_trimestre(*anio_q)} todavía.** "
                f"Falta liquidar y guardar en el histórico: "
                f"**{', '.join(faltantes)}**.\n\n"
                f"El bono mira los 3 meses del trimestre. Si un mes no está, "
                f"contaría como cero y le bajaría la categoría a todo el "
                f"mundo. Primero cerrá ese mes en la sección **Calcular**."
            )
        else:
            with col_r:
                regla = st.radio(
                    "Regla para los meses con licencia por vacaciones",
                    options=comisiones_bono.REGLAS_LICENCIA,
                    format_func=lambda r: {
                        comisiones_bono.REGLA_PISO:
                            "Piso (VIGENTE): el mes vale el mayor entre lo "
                            "real y el promedio de los otros dos — si la "
                            "licencia le bajó el mes se lo reponen, si no, no",
                        comisiones_bono.REGLA_MES_COMPLETO:
                            "Mes completo (literal del spec viejo): el mes se "
                            "reemplaza entero por el promedio de los otros dos",
                        comisiones_bono.REGLA_PROPORCIONAL:
                            "Proporcional: se reponen solo los días de "
                            "licencia, al ritmo de los otros dos meses",
                    }[r],
                    key="bono_regla",
                    horizontal=False,
                    help=(
                        "La vigente es **Piso**. Las otras dos quedan para "
                        "comparar: con *mes completo* un vendedor cuyo mes de "
                        "licencia fue el mejor del trimestre cobra MENOS que "
                        "si nadie hubiera mirado la licencia."
                    ),
                )
            if regla != comisiones_bono.REGLA_VIGENTE:
                st.warning(
                    "Estás mirando una regla de licencia que **no es la "
                    "vigente**. Sirve para comparar; el pago sale con "
                    "**Piso**."
                )

            # --- Input manual de licencia (no hay dato de RRHH en el ERP) ---
            vendedores_q = sorted(
                comisiones_bono.armar_datos_bono(df_hist_b, periodos_q)[0]
            )
            labels_mes = [
                f"{comisiones_bono.NOMBRE_MES[int(p[5:7])]} "
                f"({comisiones_bono.dias_del_mes(p)} d)"
                for p in periodos_q
            ]
            st.markdown("#### Licencias del trimestre")
            st.caption(
                "Días **calendario** de licencia por vacaciones en cada mes "
                "(no días hábiles). Este dato no está en Contabilium: se carga "
                "a mano desde la planilla de RRHH. Si la licencia cruza de un "
                "mes o de un trimestre a otro, cargá en cada mes solo los días "
                "que caen adentro — una licencia del 21/09 al 02/10 son 10 "
                "días en septiembre y 2 en el trimestre siguiente."
            )
            base_lic = pd.DataFrame(
                [[v] + [0] * 3 for v in vendedores_q],
                columns=["vendedor"] + labels_mes,
            )
            lic_edit = st.data_editor(
                base_lic,
                # Key POR TRIMESTRE: con una key fija, lo tipeado para un
                # trimestre se arrastra por posición al que se elija después.
                key=f"bono_licencias_{anio_q[0]}_Q{anio_q[1]}",
                hide_index=True,
                use_container_width=True,
                disabled=["vendedor"],
                column_config={
                    "vendedor": st.column_config.TextColumn("Vendedor"),
                    **{
                        lab: st.column_config.NumberColumn(
                            lab, min_value=0,
                            max_value=comisiones_bono.dias_del_mes(p),
                            step=1, format="%d",
                            help=(
                                "Días CALENDARIO de licencia dentro de ese "
                                "mes (0 = sin licencia). No días hábiles: el "
                                "cálculo divide por los días del mes."
                            ),
                        )
                        for lab, p in zip(labels_mes, periodos_q)
                    },
                },
            )
            licencias = comisiones_bono.licencias_desde_editor(lic_edit)

            datos_q, detalle_q = comisiones_bono.armar_datos_bono(
                df_hist_b, periodos_q, licencias, regla_licencia=regla,
            )
            bono_q = commissions.compute_bono_trimestral(datos_q)

            sin_fila = {
                v: d["meses_sin_fila"] for v, d in detalle_q.items()
                if d["meses_sin_fila"]
            }
            if sin_fila:
                st.warning(
                    "Estos vendedores no tienen fila en alguno de los meses "
                    "del trimestre y ese mes se computa como cero: "
                    + "; ".join(f"**{v}** ({', '.join(m)})"
                               for v, m in sin_fila.items())
                    + ". Si se incorporó a mitad del trimestre, revisalo "
                      "antes de pagar."
                )

            resumen_q = comisiones_bono.tabla_resumen(bono_q)
            total_bono = int(resumen_q["bono_total"].sum())
            n_a = int(((resumen_q["cat_venta"] == "A")
                       | (resumen_q["cat_cobranza"] == "A")).sum())
            k1, k2, k3 = st.columns(3)
            k1.metric("Bono total del trimestre (UYU)", _money(total_bono))
            k2.metric("Vendedores", f"{len(resumen_q)}")
            k3.metric("Con Cat A en algún pilar", f"{n_a}")

            st.markdown("#### Bono por vendedor")
            st.dataframe(
                resumen_q.style.format({
                    "com_venta_trim": "{:,.2f}",
                    "com_cobranza_trim": "{:,.2f}",
                    "bono_venta": "{:,.0f}",
                    "bono_cobranza": "{:,.0f}",
                    "bono_total": "{:,.0f}",
                }),
                use_container_width=True,
                hide_index=True,
            )

            st.markdown("#### Detalle mes a mes")
            st.caption(
                "La columna *computada* es la que clasifica y la que paga: "
                "con licencia cargada difiere de la cruda. El ✔ marca el mes "
                "que llegó al umbral pleno."
            )
            st.dataframe(
                comisiones_bono.tabla_detalle(detalle_q, periodos_q).style.format({
                    "dias_licencia": "{:,.0f}",
                    "venta_neta": "{:,.2f}",
                    "venta_computada": "{:,.2f}",
                    "cobranza": "{:,.2f}",
                    "cobranza_computada": "{:,.2f}",
                }),
                use_container_width=True,
                hide_index=True,
            )

            with st.expander("Cómo se calcula el bono", expanded=False):
                for linea in comisiones_bono.explicacion_bono(regla):
                    # El `$` suelto en markdown abre modo LaTeX.
                    st.markdown(f"- {linea.replace('$', chr(92) + '$')}")

            try:
                xlsx_bono = comisiones_bono.build_xlsx_bono(
                    bono_q, detalle_q, periodos_q,
                    comisiones_bono.label_trimestre(*anio_q)
                    + (" — SIMULACIÓN, NO SE PAGA" if simular_previgencia else ""),
                    regla,
                )
                st.download_button(
                    "Descargar bono en xlsx",
                    data=xlsx_bono,
                    file_name=(
                        f"bono_trimestral_{anio_q[0]}_Q{anio_q[1]}"
                        f"{'_SIMULACION' if simular_previgencia else ''}.xlsx"
                    ),
                    mime=("application/vnd.openxmlformats-officedocument"
                          ".spreadsheetml.sheet"),
                )
            except Exception as e:  # noqa: BLE001
                st.error(f"Error generando el xlsx del bono: {e}")



# ---------------------------------------------------------------------
# SECCIÓN HISTÓRICO
# ---------------------------------------------------------------------

if seccion == _SECCIONES[2]:
    st.markdown("### Histórico acumulado de comisiones")
    st.caption(
        "Tabla actualizada automáticamente cada vez que tocás "
        "**Guardar en histórico**. Vive en Google Sheet — podés "
        "abrirla directamente desde Drive si necesitás editar manual."
    )

    try:
        df_hist = _read_historico_cached()
    except gsheets.CredencialesError as e:
        st.error(f"Credenciales de Google Sheets mal configuradas: {e}")
        df_hist = pd.DataFrame()
    except gsheets.GsheetsError as e:
        st.error(f"Error con Google Sheets: {e}")
        df_hist = pd.DataFrame()
    except Exception as e:  # noqa: BLE001
        st.error(f"Error inesperado: {type(e).__name__}: {e}")
        df_hist = pd.DataFrame()

    if df_hist.empty:
        st.info(
            "El histórico está vacío. Calculá un mes y tocá "
            "**Guardar en histórico**."
        )
    else:
        # KPIs del histórico
        n_periodos = df_hist["periodo"].nunique()
        n_vendedores = df_hist["vendedor"].nunique()
        total_pagado = int(df_hist["comision_neta"].sum())
        col_a, col_b, col_c = st.columns(3)
        col_a.metric("Períodos", f"{n_periodos:,}")
        col_b.metric("Vendedores únicos", f"{n_vendedores:,}")
        col_c.metric("Total acumulado (UYU)", f"{total_pagado:,.0f}")

        st.markdown("#### Tabla cronológica")
        df_hist_show = df_hist.sort_values(["periodo", "vendedor"], ascending=[False, True])
        st.dataframe(
            df_hist_show.style.format(
                {
                    "ventas": "{:,.2f}",
                    "cobranzas": "{:,.2f}",
                    "comision_neta": "{:,.0f}",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

        # Pivot vendedor × período
        st.markdown("#### Pivot vendedor × período")
        pivot = df_hist.pivot_table(
            index="vendedor",
            columns="periodo",
            values="comision_neta",
            aggfunc="sum",
            fill_value=0,
        )
        pivot = pivot[sorted(pivot.columns)]
        # Total a la derecha
        pivot["TOTAL"] = pivot.sum(axis=1)
        # Total fila
        pivot.loc["TOTAL"] = pivot.sum()
        st.dataframe(
            pivot.style.format("{:,.0f}"),
            use_container_width=True,
        )
