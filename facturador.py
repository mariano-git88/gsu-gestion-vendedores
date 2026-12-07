"""
facturador.py — Módulo de facturación masiva contra la API REST de Contabilium UY.

Workflow de 3 endpoints, validado end-to-end en sesión 13 (2026-05-05):
    1. POST /api/comprobantes/crear            → {Id: int} (borrador)
    2. GET  /api/comprobantes/emitirFE?id=     → {CAE, Numero, FiscalUrl, ...}
    3. GET  /api/comprobantes/obtenerPdf/?id=  → bytes PDF binario

Caveats operativos críticos:
  - **`crear` ya genera movimientos de stock + asientos contables** aunque
    sea borrador. Si el flujo se interrumpe entre `crear` y `emitirFE`, el
    borrador queda colgado con `Numero: "FAC A-00000000"`. Se elimina con
    DELETE para revertir movimientos.
  - **No se permiten peticiones concurrentes en facturación electrónica**
    (lo dice el PDF oficial). El run masivo debe ser estrictamente secuencial.
  - **Throttling UY: 15 req / 10s**. Excederlo → bloqueo por IP × 1 minuto.
  - **`CondicionVenta` espera el NOMBRE del combo como string** (ej.
    "30 Cuenta Corriente"), NO el ID numérico. El JSON exportado de la
    colección Postman pública miente; el PDF oficial lo confirma. Sin este
    fix la API tira HTTP 500 NullReferenceException.
  - **`IdConcepto` debe ser un ID válido del catálogo** — `null` o `""`
    causa NRE. Las órdenes con línea libre no son facturables vía API.
  - **La orden de venta NO queda vinculada al comprobante** post-emisión.
    El comprobante guarda `RefExterna` (= idOrden) pero el `IDComprobante`
    de la orden permanece en 0. Ver `cargar_facturas_via_api()` para el
    patrón anti-doble-facturación basado en RefExterna.

Excepción explícita en `claude.md.txt`: este módulo es el ÚNICO lugar
del proyecto autorizado a llamar endpoints de escritura de la API.
"""

from __future__ import annotations

import time
from datetime import date, timedelta

import requests

import api_loader
from vendedores import VENDEDORES, VENDEDOR_REEMPLAZO

# Lookup invertido: {email_uppercase: id_vendedor}. Se usa para resolver
# el `IDVendedor` que va al body de POST /api/comprobantes/crear, dado
# que la orden trae `Vendedor` como email.
_VENDEDOR_EMAIL_A_ID: dict[str, int] = {
    email.upper(): vid for vid, email in VENDEDORES.items()
}

# =====================================================================
# Constantes
# =====================================================================

# Throttling UY: 15 req / 10s = 1 req cada ~0.67s. Margen: 0.7s.
THROTTLE_DELAY = 0.7

# Discriminador de borrador. Comprobantes en estado borrador tienen
# `Numero` con todos ceros después del prefijo de letra.
SUFIJO_BORRADOR = "-00000000"

# Default UYU. Los items de las órdenes traen IDMoneda en la respuesta;
# si por alguna razón no viene, asumimos UYU.
ID_MONEDA_UYU = 794

# Días de vencimiento que se setean en el comprobante. Si dejamos
# FechaVencimiento=None, Contabilium aplica un default de 10 días que
# Suprabond NO usa — el negocio opera a 30 días contra cliente B2B.
# Cambiar acá si se ajusta la política.
DIAS_VENCIMIENTO_DEFAULT = 30

# Tasas de IVA que la API puede recibir sin que nadie las haya revisado.
# En Uruguay son 22 (básico) y 10 (mínimo).
#
# **El 0 NO está acá a propósito.** Un item con IVA 0 puede ser un producto
# exento de verdad o un producto cargado sin IVA en el catálogo — desde acá
# son indistinguibles, y Valeria Falero reportó (2026-08-31) que "productos
# sin el IVA" es uno de los errores que caza a ojo antes de facturar. Emitir
# con la tasa adivinada es peor que frenar: la factura sale mal y se
# corrige con nota de crédito a mano, que no se puede automatizar.
#
# Si algún día GSU vende algo genuinamente exento, agregar 0.0 acá y
# documentar cuál es el producto.
IVA_TASAS_VALIDAS = frozenset({10.0, 22.0})

# Clientes que NO se pueden facturar sin adenda.
#
# Contabilium no tiene sucursales, así que la sucursal a la que va la
# mercadería y el número de orden de compra del cliente se escriben a mano en
# la adenda al emitir. Valeria Falero (2026-08-31): las grandes superficies no
# las factura con la herramienta masiva justamente por esto, y Kroser es un
# caso puntual que también pide la OC en la factura.
#
# Ese dato hoy NO existe en ningún sistema: la orden lleva un texto fijo en
# Observaciones (ver pedidos_orden.OBSERVACIONES_ADENDA) y la planilla del
# vendedor no tiene columna para la sucursal ni para la OC. Mientras siga así,
# estas facturas las emite quien tenga el dato — no el depósito.
#
# Se matchea por texto contenido en la razón social, en mayúsculas. Un match
# de más solo obliga a escribir algo en la adenda; un match de menos deja la
# factura como estaba. **Conviene revisar estos nombres contra las razones
# sociales reales de Contabilium.**
CLIENTES_QUE_EXIGEN_ADENDA = (
    "TIENDA INGLESA",
    "DISCO",
    "DEVOTO",
    "GEANT",
    "SODIMAC",
    "MOSCA",
    "KROSER",
)

# Últimos días del mes en que conviene avisar antes de facturar a una gran
# superficie. Valeria: "se factura 31/08 y se entrega al otro día 01/09 y las
# grandes superficies no reciben al siguiente mes". Es un aviso, no un
# bloqueo: no sabemos la fecha de entrega, así que el número es una heurística
# y equivocarlo solo cuesta una línea de texto de más.
DIAS_FIN_DE_MES_AVISO = 2

USER_AGENT = "GSU-Facturador/1.0"
DEFAULT_TIMEOUT = 60


# =====================================================================
# Excepciones
# =====================================================================

class FacturadorError(api_loader.ApiError):
    """Error en operación de facturación masiva."""


class BorradorYaEmitidoError(FacturadorError):
    """Se intentó eliminar un comprobante que ya tiene CAE."""


class OrdenNoFacturableError(FacturadorError):
    """La orden no es facturable (anulada, ya facturada, sin items, etc.)."""


class IvaNoConfiableError(OrdenNoFacturableError):
    """Un item de la orden tiene un IVA que no se puede usar sin revisar.

    Se levanta cuando el IVA no viene, viene vacío, o viene con una tasa
    que no es 22 ni 10. Antes esto se tapaba con un default de 22.
    """


# =====================================================================
# Throttling
# =====================================================================

_last_request_at: float = 0.0


def _throttle() -> None:
    """Bloquea hasta que pasen al menos THROTTLE_DELAY segundos desde el
    último request. Llamado por todos los helpers HTTP de este módulo.
    Implementación naive: process-local, mono-thread (la API no admite
    concurrencia en facturación electrónica de todos modos)."""
    global _last_request_at
    elapsed = time.time() - _last_request_at
    if elapsed < THROTTLE_DELAY:
        time.sleep(THROTTLE_DELAY - elapsed)
    _last_request_at = time.time()


# =====================================================================
# HTTP helpers (refresh de token + throttling)
# =====================================================================

def _headers(session: api_loader.ApiSession, content_json: bool = True) -> dict:
    h = {
        "Authorization": f"Bearer {session.access_token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if content_json:
        h["Content-Type"] = "application/json"
    return h


def _refresh_si_expirado(session: api_loader.ApiSession) -> api_loader.ApiSession:
    if session.is_expired():
        return api_loader.obtener_token(session.client_id, session.client_secret)
    return session


def _get(session: api_loader.ApiSession, path: str
         ) -> tuple[api_loader.ApiSession, requests.Response]:
    session = _refresh_si_expirado(session)
    _throttle()
    r = requests.get(
        f"{api_loader.BASE_URL}{path}",
        headers=_headers(session),
        timeout=DEFAULT_TIMEOUT,
    )
    if r.status_code == 401:
        session = api_loader.obtener_token(session.client_id, session.client_secret)
        _throttle()
        r = requests.get(
            f"{api_loader.BASE_URL}{path}",
            headers=_headers(session),
            timeout=DEFAULT_TIMEOUT,
        )
    return session, r


def _post(session: api_loader.ApiSession, path: str, body: dict
          ) -> tuple[api_loader.ApiSession, requests.Response]:
    session = _refresh_si_expirado(session)
    _throttle()
    r = requests.post(
        f"{api_loader.BASE_URL}{path}",
        headers=_headers(session),
        json=body,
        timeout=DEFAULT_TIMEOUT,
    )
    if r.status_code == 401:
        session = api_loader.obtener_token(session.client_id, session.client_secret)
        _throttle()
        r = requests.post(
            f"{api_loader.BASE_URL}{path}",
            headers=_headers(session),
            json=body,
            timeout=DEFAULT_TIMEOUT,
        )
    return session, r


def _delete(session: api_loader.ApiSession, path: str
            ) -> tuple[api_loader.ApiSession, requests.Response]:
    session = _refresh_si_expirado(session)
    _throttle()
    r = requests.delete(
        f"{api_loader.BASE_URL}{path}",
        headers=_headers(session),
        timeout=DEFAULT_TIMEOUT,
    )
    if r.status_code == 401:
        session = api_loader.obtener_token(session.client_id, session.client_secret)
        _throttle()
        r = requests.delete(
            f"{api_loader.BASE_URL}{path}",
            headers=_headers(session),
            timeout=DEFAULT_TIMEOUT,
        )
    return session, r


# =====================================================================
# Lectura — combos
# =====================================================================

def cargar_condiciones_venta(
    session: api_loader.ApiSession,
) -> tuple[api_loader.ApiSession, list[dict]]:
    """GET /api/usuarios/condicionesVenta. Devuelve list[{ID, Nombre, Activa, ...}]."""
    session, r = _get(session, "/api/usuarios/condicionesVenta")
    if r.status_code != 200:
        raise FacturadorError(f"condicionesVenta: HTTP {r.status_code} | {r.text[:200]}")
    data = r.json()
    return session, data if isinstance(data, list) else []


def cargar_puntos_venta(
    session: api_loader.ApiSession,
) -> tuple[api_loader.ApiSession, list[dict]]:
    """GET /api/puntosdeventa/search. Devuelve list[{Id, Nombre, Activo, ...}]."""
    session, r = _get(session, "/api/puntosdeventa/search")
    if r.status_code != 200:
        raise FacturadorError(f"puntosdeventa: HTTP {r.status_code} | {r.text[:200]}")
    data = r.json()
    return session, data if isinstance(data, list) else []


def cargar_inventarios(
    session: api_loader.ApiSession,
) -> tuple[api_loader.ApiSession, list[dict]]:
    """GET /api/inventarios/getDepositos. Devuelve list[{Id, Nombre, Activo, ...}]."""
    session, r = _get(session, "/api/inventarios/getDepositos")
    if r.status_code != 200:
        raise FacturadorError(f"inventarios: HTTP {r.status_code} | {r.text[:200]}")
    data = r.json()
    return session, data if isinstance(data, list) else []


def resolver_condicion_venta_nombre(
    session: api_loader.ApiSession,
    condicion_venta_id: int,
) -> tuple[api_loader.ApiSession, str]:
    """Mapea ID → Nombre del combo de condiciones de venta. Necesario porque
    el body de POST /comprobantes/crear espera el Nombre como string, no el ID.
    """
    session, items = cargar_condiciones_venta(session)
    for it in items:
        ids = (it.get("ID"), it.get("Id"), it.get("id"))
        if condicion_venta_id in ids:
            nombre = it.get("Nombre") or it.get("nombre")
            if nombre:
                return session, nombre
    raise FacturadorError(
        f"Condición de venta {condicion_venta_id} no encontrada en "
        f"/api/usuarios/condicionesVenta"
    )


# =====================================================================
# Lectura — anti-doble-facturación
# =====================================================================

def cargar_facturas_via_api(
    session: api_loader.ApiSession,
    fecha_desde: str,
    fecha_hasta: str,
) -> tuple[api_loader.ApiSession, dict[str, int]]:
    """Devuelve {RefExterna: IDComprobante} de comprobantes EMITIDOS via API
    en el rango. Excluye borradores (Numero ending en `-00000000`).

    Caveat documentado: el server NO soporta filtro por RefExterna
    (`?refExterna=X` lo ignora silenciosamente). Hay que paginar todo y
    filtrar client-side. ~21 páginas para 1000 items, ~35-42s con throttling.

    Llamar UNA sola vez al inicio del run masivo, comparar contra ids de
    órdenes candidatas en memoria.

    Args:
      fecha_desde, fecha_hasta: "YYYY-MM-DD". Rango cubre TODAS las facturas
        que pudieran tener `RefExterna` apuntando a las órdenes a procesar.
        Conservador: usar mes anterior + mes actual.
    """
    path = f"/api/comprobantes/search?fechaDesde={fecha_desde}&fechaHasta={fecha_hasta}"
    session, items = api_loader.api_paginate(session, path)

    out: dict[str, int] = {}
    for it in items:
        numero = str(it.get("Numero") or "")
        if not numero or numero.endswith(SUFIJO_BORRADOR):
            continue  # excluye borradores
        ref = str(it.get("RefExterna") or "").strip()
        if not ref:
            continue  # comprobantes emitidos via UI no tienen RefExterna
        id_comp = it.get("Id") or it.get("ID") or 0
        out[ref] = int(id_comp)
    return session, out


# =====================================================================
# Lectura — orden de venta
# =====================================================================

def comprobante_de_la_orden(
    session: api_loader.ApiSession,
    id_orden: int,
    *,
    dias_atras: int = 60,
) -> tuple[api_loader.ApiSession, dict | None]:
    """El comprobante EMITIDO que corresponde a esta orden, o None.

    **Para las facturas del camino crear + emitirFE**, este es el
    anti-doble-facturación de verdad, no el estado de la orden: ahí la orden
    no queda vinculada (`IDComprobante` se queda en 0) y el vínculo lo guarda
    el comprobante en `RefExterna`. Las de `facturarOV` (desde 2026-12-07) NO
    llevan RefExterna: esas se ven en `IDComprobante` de la orden, que
    `facturar_orden` revisa primero.

    Hace falta poder preguntarlo para UNA orden: el estado "Cancelada" no
    alcanza para saber si ya se facturó — una orden se cancela al emitir
    (para liberar la reserva) y también se puede cancelar sin haber emitido
    nada. Son dos situaciones opuestas con el mismo estado.

    El server ignora `?refExterna=`, así que hay que traer el rango y
    filtrar acá.
    """
    hasta = date.today()
    desde = hasta - timedelta(days=dias_atras)
    path = (
        f"/api/comprobantes/search"
        f"?fechaDesde={desde.isoformat()}&fechaHasta={hasta.isoformat()}"
    )
    session, items = api_loader.api_paginate(session, path)

    objetivo = str(id_orden).strip()
    for it in items:
        numero = str(it.get("Numero") or "")
        if not numero or numero.endswith(SUFIJO_BORRADOR):
            continue  # los borradores no cuentan como facturado
        if str(it.get("RefExterna") or "").strip() == objetivo:
            return session, it
    return session, None


def obtener_orden(
    session: api_loader.ApiSession,
    id_orden: int,
) -> tuple[api_loader.ApiSession, dict]:
    """GET /api/ordenesventa/?id= → detalle completo de la orden."""
    session, r = _get(session, f"/api/ordenesventa/?id={id_orden}")
    if r.status_code != 200:
        raise FacturadorError(
            f"ordenesventa/?id={id_orden}: HTTP {r.status_code} | {r.text[:200]}"
        )
    return session, r.json()


# =====================================================================
# Buzón de armados del depósito
# =====================================================================

def derivar_estado_armados(df_eventos):
    """Del log de eventos del buzón, deriva una fila por orden con su
    estado actual.

    El buzón es append-only: la app de Picking apenda un evento `armado`
    (y lo puede reintentar, así que puede haber duplicados), y el
    facturador apenda `facturado` cuando emite. **El estado de una orden
    es su último evento**, ordenando por timestamp.

    Devuelve un DataFrame con las columnas del evento representativo de cada
    orden más `estado` ("armado" | "anulado" | "facturado"), `items` ya deserializado
    (lista de dicts; lista vacía si el JSON viene roto o ausente) y
    `rearmado_post_factura`.

    **`facturado` pisa a `armado`, aunque el `armado` sea posterior.** No
    alcanza con "gana el último evento": la PC del depósito reintenta los
    envíos que le fallaron, así que un armado viejo puede aterrizar en el
    buzón después de que la orden ya se facturó. Con la regla del último
    evento, esa orden volvía a la cola de Valeria y quedaba expuesta a que
    se facturara dos veces. Una factura emitida es un documento fiscal: ante
    la duda, la orden se queda afuera de la cola.

    Cuando eso pasa se marca `rearmado_post_factura` para que la pantalla lo
    pueda avisar, porque también puede ser un armado nuevo de verdad.

    **`anulado` saca la orden de la cola, pero solo hasta el próximo armado.**
    Lo escribe el depósito (supervisor) o administración cuando el cliente
    cancela o cuando el pedido se modificó y se va a volver a armar. Entre
    `armado` y `anulado` gana el más nuevo: si después de anularla se la
    vuelve a armar, vuelve a la cola con el armado nuevo. Lo pidió Gabriel
    Parodi el 30/9/2026 por la NP 12773: Contabilium no distingue "cancelada
    por el cliente" de "cancelada para liberar el stock", así que la orden se
    quedaba en la cola sin forma de sacarla. `facturado` sigue pisando a todo.

    Función pura: no toca red ni Sheets, para poder testearla.
    """
    import json as _json

    import pandas as pd

    cols_salida = ["estado", "items"]
    if df_eventos is None or df_eventos.empty:
        vacio = pd.DataFrame(
            {c: pd.Series(dtype="object") for c in
             list(getattr(df_eventos, "columns", [])) + cols_salida}
        )
        return vacio

    df = df_eventos.copy()
    df["id_orden"] = df["id_orden"].astype(str).str.strip()
    df = df[df["id_orden"] != ""]
    if df.empty:
        df["estado"] = pd.Series(dtype="object")
        df["items"] = pd.Series(dtype="object")
        return df

    # Orden estable: por timestamp, y ante empate por el orden de aparición
    # en la planilla (que es el orden en que se apendaron las filas).
    df["_orden_original"] = range(len(df))
    # format="ISO8601" no es decorativo: el picking escribe "...123Z" y el
    # facturador "...123456-03:00". Sin él, pandas infiere el formato de la
    # PRIMERA fila y convierte en NaT, sin avisar, las que no calzan. Una
    # anulación con NaT queda ordenada como la más vieja y la orden vuelve a
    # la cola.
    df["_ts"] = pd.to_datetime(
        df["timestamp"], errors="coerce", utc=True, format="ISO8601"
    )
    df["_evento"] = df["evento"].astype(str).str.strip().str.lower()
    df["_es_factura"] = df["_evento"] == "facturado"

    # Ordenamos con los `facturado` al final de cada grupo: así el `.last()`
    # se queda con la factura si existe, y con el armado más nuevo si no.
    df = df.sort_values(
        ["_es_factura", "_ts", "_orden_original"], na_position="first"
    )

    ultimo = df.groupby("id_orden", as_index=False).last()
    ultimo["estado"] = ultimo["_evento"]

    # ¿Llegó algún `armado` después de la factura? Puede ser un reintento
    # tardío (inofensivo) o un rearmado real (hay que mirarlo).
    ts_factura = (
        df[df["_es_factura"]].groupby("id_orden")["_ts"].max().rename("_ts_fact")
    )
    # Solo armados: una anulación posterior a la factura no es un rearmado.
    ts_armado = (
        df[df["_evento"] == "armado"].groupby("id_orden")["_ts"].max().rename("_ts_arm")
    )
    marcas = pd.concat([ts_factura, ts_armado], axis=1)
    marcas["rearmado_post_factura"] = (
        marcas["_ts_fact"].notna()
        & marcas["_ts_arm"].notna()
        & (marcas["_ts_arm"] > marcas["_ts_fact"])
    )
    ultimo = ultimo.merge(
        marcas[["rearmado_post_factura"]], left_on="id_orden",
        right_index=True, how="left",
    )
    ultimo["rearmado_post_factura"] = ultimo["rearmado_post_factura"].fillna(False)

    def _parsear_items(raw):
        if not raw:
            return []
        try:
            datos = _json.loads(raw)
            return datos if isinstance(datos, list) else []
        except (ValueError, TypeError):
            # Un JSON cortado (celda truncada) no puede tumbar la pantalla:
            # la orden se muestra igual, sin detalle.
            return []

    ultimo["items"] = ultimo["items_json"].apply(_parsear_items)

    internas = ["_ts", "_orden_original", "_evento", "_es_factura"]
    return ultimo.drop(columns=internas).reset_index(drop=True)


def armados_pendientes_de_facturar(df_eventos):
    """Órdenes que el depósito armó y todavía nadie facturó.

    Es `derivar_estado_armados` filtrado por estado == "armado", ordenado
    por fecha de armado (las más viejas primero, que son las que más
    apuran).
    """
    estado = derivar_estado_armados(df_eventos)
    if estado.empty:
        return estado
    pendientes = estado[estado["estado"] == "armado"]
    if pendientes.empty:
        return pendientes
    return pendientes.sort_values("timestamp").reset_index(drop=True)


# Margen hacia atrás desde el armado más viejo: la orden se crea ANTES de
# armarse (a veces semanas, si esperó mercadería), y el search de órdenes
# filtra por fecha de creación.
DIAS_MARGEN_CRUCE = 30
DIAS_MIN_CRUCE = 90
DIAS_MAX_CRUCE = 365


def dias_para_cruzar(pendientes, hoy: date | None = None) -> int:
    """Cuántos días hacia atrás hay que mirar en Contabilium para saber si los
    armados de la cola ya se facturaron.

    Era un 90 fijo. El 4/12/2026 los armados del 2 al 7/9 quedaron afuera de la
    ventana: la app no los encontraba, los mostraba como "esperando factura"
    (58 de 60, todos ya facturados) y los consultaba de a uno, lo que la volvía
    lentísima. Ahora la ventana arranca en el armado pendiente más viejo, menos
    un margen, con piso de 90 y techo de 365 días.
    """
    import pandas as pd

    hoy = hoy or date.today()
    if pendientes is None or len(pendientes) == 0 or "timestamp" not in pendientes:
        return DIAS_MIN_CRUCE
    ts = pd.to_datetime(pendientes["timestamp"], errors="coerce", utc=True,
                        format="ISO8601").dropna()
    if ts.empty:
        return DIAS_MIN_CRUCE
    dias = (hoy - ts.min().date()).days + DIAS_MARGEN_CRUCE
    return max(DIAS_MIN_CRUCE, min(DIAS_MAX_CRUCE, dias))


# =====================================================================
# Mapeo de orden a body de POST /api/comprobantes/crear
# =====================================================================

OBSERVACIONES_MAX = 500

# Machete de cuentas bancarias que va al pie de TODA factura.
#
# Está duplicado a propósito de `pedidos_orden.OBSERVACIONES_ADENDA`: importar
# ese módulo acá tarda ~40s. `test_el_machete_no_se_desincronizo` falla si
# alguien cambia uno y no el otro.
#
# **Por qué hace falta acá:** hasta ahora el machete llegaba a la factura
# porque venía en las Observaciones de la ORDEN, que las escribe Carga de
# Pedidos. Pero las órdenes creadas a mano en la web de Contabilium tienen
# Observaciones vacías —13 de 60 en agosto-septiembre 2026, casi todas de
# Sodimac— y esas facturas salían sin el machete. No lo borraba nadie: nunca
# estuvo. Valeria lo notó el 2/9 al escribir una adenda, porque ahí quedaba
# la adenda sola y se veía.
MACHETE_CUENTAS = (
    "Cuentas bancarias habilitadas para cobros: "
    "BROU 110954910-00001 || ITAÚ 9818174 || BBVA 25540491 || "
    "SANTANDER Sucursal: 0073 Cuenta: 1391763. "
    "Consultas a pedidos@suprabond.com.uy o 093 900 536"
)


# Sellos que Contabilium ESCRIBE SOLO en las Observaciones de la orden.
#
# Al cancelar una orden desde la web, Contabilium **pisa** ese campo con
# "Anulada manualmente por usuario FULANO@…". Como la factura copia las
# Observaciones de la orden, esa leyenda terminaba impresa en el PDF que ve el
# cliente, y encima se llevaba puesto el machete de cuentas bancarias.
#
# Visto el 7/9/2026 en la orden 00012322 de SODIMAC: la factura salió con
# "PLAZA ITALIA - OC #499107 | Anulada manualmente por usuario OPVALERIA@…".
# Y cancelar la orden es un paso NORMAL de nuestro circuito: es cómo se libera
# el stock que la orden se reserva a sí misma.
_SELLOS_INTERNOS = (
    "anulada manualmente por usuario",
    "anulado manualmente por usuario",
    "cancelada manualmente por usuario",
    "cancelado manualmente por usuario",
)


def limpiar_observaciones_de_la_orden(observaciones: str) -> str:
    """Saca los sellos internos de Contabilium del texto de la orden.

    Las Observaciones de la orden NO son texto confiable para imprimir en una
    factura: además de lo que escribimos nosotros, Contabilium mete ahí sus
    propias leyendas de auditoría.
    """
    texto = (observaciones or "").strip()
    if not texto:
        return ""
    # El sello puede venir solo o pegado al resto con separadores.
    partes = [
        p.strip() for p in texto.replace("\r", "").split("\n")
        for p in p.split(" | ")
    ]
    limpias = [
        p for p in partes
        if p and not any(sello in p.lower() for sello in _SELLOS_INTERNOS)
    ]
    return " | ".join(limpias).strip()


def _observaciones_con_adenda(observaciones: str, adenda: str | None) -> str:
    """Combina la adenda de administración con las Observaciones de la orden,
    respetando el tope de caracteres.

    **La adenda va primero y nunca se recorta.** Las Observaciones de las
    órdenes de GSU arrancan con el machete de cuentas bancarias (~230
    caracteres), así que si la adenda fuera al final y hubiera que cortar,
    lo que se perdería sería justo el dato que hace falta: la sucursal de
    Sodimac o el número de orden de compra del cliente. Prefiero perder el
    machete, que se repite en todas las facturas.

    OJO: el tope de 500 es una defensa nuestra, no un límite confirmado de
    la API de Contabilium. Habría que medirlo con una factura real.
    """
    adenda = (adenda or "").strip()
    observaciones = limpiar_observaciones_de_la_orden(observaciones)

    # Si la orden no trae Observaciones —o lo único que traía era un sello
    # interno de Contabilium— poner el machete igual: es texto fijo de la
    # empresa y va en todas las facturas, no depende de cómo se creó la orden
    # ni de si alguien la canceló en el medio.
    if not observaciones:
        observaciones = MACHETE_CUENTAS
    elif MACHETE_CUENTAS not in observaciones:
        observaciones = f"{observaciones} | {MACHETE_CUENTAS}"

    if not adenda:
        return observaciones[:OBSERVACIONES_MAX]
    if not observaciones:
        return adenda[:OBSERVACIONES_MAX]

    separador = " | "
    espacio_restante = OBSERVACIONES_MAX - len(adenda) - len(separador)
    if espacio_restante <= 0:
        return adenda[:OBSERVACIONES_MAX]
    return f"{adenda}{separador}{observaciones[:espacio_restante]}"


def _iva_del_item(item: dict, id_orden: object) -> float:
    """Devuelve la tasa de IVA del item, o levanta si no es confiable.

    Antes acá había `float(it.get("Iva") or 22)`. Ese default hacía dos
    cosas malas en silencio: emitía con 22 un producto que venía sin IVA
    cargado, y convertía un IVA 0 legítimo en 22 (`0 or 22` es 22).
    Ninguna de las dos se veía en ningún lado hasta que llegaba el
    reclamo del cliente.
    """
    crudo = item.get("Iva")
    concepto = str(item.get("Concepto") or item.get("IdConcepto") or "sin nombre")

    if crudo is None or (isinstance(crudo, str) and not crudo.strip()):
        raise IvaNoConfiableError(
            f"Orden {id_orden}: el producto \"{concepto}\" no trae IVA. "
            f"Revisalo en el catálogo de Contabilium: no se puede "
            f"facturar esta orden hasta corregirlo."
        )

    try:
        tasa = float(crudo)
    except (TypeError, ValueError):
        raise IvaNoConfiableError(
            f"Orden {id_orden}: el producto \"{concepto}\" trae un IVA "
            f"ilegible ({crudo!r}). No se puede facturar esta orden."
        ) from None

    if tasa not in IVA_TASAS_VALIDAS:
        esperadas = " o ".join(f"{t:g}" for t in sorted(IVA_TASAS_VALIDAS))
        raise IvaNoConfiableError(
            f"Orden {id_orden}: el producto \"{concepto}\" tiene IVA "
            f"{tasa:g}%, que no es {esperadas}%. Si está bien cargado hay "
            f"que facturarlo desde Contabilium; si está mal, corregí el "
            f"producto. No se puede facturar esta orden desde acá."
        )

    return tasa


# Tag que Contabilium usa para el formato de factura electrónica de las
# cadenas del Grupo Disco. Está en la ficha del cliente (y del proveedor),
# en "Datos complementarios > Categorías (tags)".
TAG_FORMATO_ESPECIAL = "ASU"


def cliente_tiene_tag(
    session: api_loader.ApiSession,
    id_cliente: int | str,
    tag: str = TAG_FORMATO_ESPECIAL,
) -> tuple[api_loader.ApiSession, bool]:
    """¿La ficha del cliente tiene este tag?

    `GET /api/clientes/?id=` devuelve `Tags: ['ASU']` (o None). Se pregunta
    por el tag y no por una lista de razones sociales para que dar de alta
    otra cadena no requiera tocar el código.
    """
    session, r = _get(session, f"/api/clientes/?id={id_cliente}")
    if r.status_code != 200:
        return session, False
    tags = r.json().get("Tags") or []
    if isinstance(tags, str):
        tags = [tags]
    return session, any(str(t).strip().upper() == tag.upper() for t in tags)


def cliente_exige_adenda(comprador: str) -> str | None:
    """El nombre de la lista que matchea con el cliente, o None.

    Sirve para no dejar emitir sin sucursal ni número de orden de compra a
    los clientes que los exigen en la factura.
    """
    nombre = (comprador or "").upper()
    for clave in CLIENTES_QUE_EXIGEN_ADENDA:
        if clave in nombre:
            return clave
    return None


def es_fin_de_mes(fecha: date | None = None) -> bool:
    """True en los últimos DIAS_FIN_DE_MES_AVISO días del mes."""
    fecha = fecha or date.today()
    dia_siguiente_mes = (fecha.replace(day=28) + timedelta(days=4)).replace(day=1)
    ultimo_dia = (dia_siguiente_mes - timedelta(days=1)).day
    return (ultimo_dia - fecha.day) < DIAS_FIN_DE_MES_AVISO


def diagnosticar_stock(
    session: api_loader.ApiSession,
    orden: dict,
    inventario_nombre: str = "VENTAS",
) -> tuple[api_loader.ApiSession, list[dict]]:
    """Qué items de la orden no tienen stock LIBRE suficiente.

    Contabilium rechaza la factura con "El producto no tiene stock
    suficiente en el inventario seleccionado" sin decir cuál producto ni
    cuánto falta, así que hay que ir a buscarlo.

    **Valida contra el stock libre (actual − reservado), y la propia orden
    reserva su mercadería.** Cuando el stock justo alcanza, la reserva de
    esa misma orden lo deja en cero y la factura se rechaza aunque la
    mercadería esté físicamente ahí. Visto el 1/9/2026 en la orden 00012321
    de Sodimac: ABROJO SUJETADOR pedía 3, había 3, reservados 3, libre 0.

    Devuelve una fila por item problemático con lo que hace falta para
    entenderlo: pedido, stock del depósito, reservado, libre y dónde más
    hay stock.
    """
    problemas = []
    for it in orden.get("Items") or []:
        codigo = str(it.get("Codigo") or "").strip()
        if not codigo:
            continue
        session, r = _get(session, f"/api/inventarios/getStockBySKU?codigo={codigo}")
        if r.status_code != 200:
            continue
        datos = r.json()
        depositos = {
            str(d.get("Codigo") or "").strip(): d for d in (datos.get("stock") or [])
        }
        dep = depositos.get(inventario_nombre)
        if dep is None:
            continue
        pedido = float(it.get("Cantidad") or 0)
        libre = float(dep.get("StockConReservas") or 0)
        if libre >= pedido:
            continue
        otros = {
            n: float(d.get("StockActual") or 0)
            for n, d in depositos.items()
            if n != inventario_nombre and float(d.get("StockActual") or 0) > 0
        }
        problemas.append({
            "concepto": it.get("Concepto") or codigo,
            "codigo": codigo,
            "pedido": pedido,
            "stock": float(dep.get("StockActual") or 0),
            "reservado": float(dep.get("StockReservado") or 0),
            "libre": libre,
            "otros_depositos": otros,
        })
    return session, problemas


def revisar_iva_de_la_orden(orden: dict) -> list[str]:
    """Los problemas de IVA de una orden, sin levantar excepción.

    Sirve para avisar ANTES de que alguien apriete "Emitir": el guard duro
    vive en `_iva_del_item`, pero descubrir el problema recién al apretar
    el botón es una mala pantalla para el depósito.
    """
    id_orden = orden.get("ID") or orden.get("Id") or orden.get("id") or 0
    problemas = []
    for it in orden.get("Items") or []:
        try:
            _iva_del_item(it, id_orden)
        except IvaNoConfiableError as exc:
            problemas.append(str(exc))
    return problemas


def mapear_orden_a_body_crear(
    orden: dict,
    condicion_venta_nombre: str,
    punto_venta_id: int,
    inventario_id: int,
    *,
    tipo_fc: str = "FAC",
    fecha_emision: date | None = None,
    vendedor_email_override: str | None = None,
    adenda: str | None = None,
) -> dict:
    """Construye el body validado para POST /api/comprobantes/crear.

    Schema confirmado contra PDF oficial de Contabilium UY (sesión 13).
    NO incluir `IDCondicionVenta` (integer) — el campo correcto es
    `CondicionVenta` (string nombre).

    Args:
      orden: respuesta de obtener_orden() o de /api/ordenesventa/?id=.
      condicion_venta_nombre: STRING nombre del combo. Resolver con
        resolver_condicion_venta_nombre() si solo se tiene el ID.
      punto_venta_id, inventario_id: IDs de los combos.
      tipo_fc: "FAC" para UY (default). En AR sería "FCE"/"FCB".
      fecha_emision: default = hoy.
      adenda: texto libre que administración agrega al facturar
        (sucursal de Sodimac, número de orden de compra del cliente).
        Se antepone a las Observaciones de la orden — ver
        `_observaciones_con_adenda` para el porqué del orden.

    Levanta OrdenNoFacturableError si la orden tiene problemas estructurales
    (sin items, items con IdConcepto null, etc.).
    """
    id_orden = orden.get("ID") or orden.get("Id") or orden.get("id") or 0

    items_orden = orden.get("Items") or []
    if not items_orden:
        raise OrdenNoFacturableError(f"Orden {id_orden} no tiene items.")

    items_body = []
    id_moneda_item: int | None = None
    for it in items_orden:
        id_concepto = it.get("IdConcepto")
        if id_concepto in (None, "", 0):
            raise OrdenNoFacturableError(
                f"Orden {id_orden} tiene item con IdConcepto inválido "
                f"(línea libre no soportada por API). "
                f"Item: {it.get('Concepto')!r}"
            )
        items_body.append({
            "IdConcepto": id_concepto,
            "Cantidad": float(it.get("Cantidad") or 0),
            "Concepto": it.get("Concepto", ""),
            "PrecioUnitario": float(api_loader.parse_monto_uy(it.get("PrecioUnitario"))),
            "Iva": _iva_del_item(it, id_orden),
            "Bonificacion": float(it.get("Bonificacion") or 0),
        })
        if id_moneda_item is None and it.get("IDMoneda"):
            id_moneda_item = int(it.get("IDMoneda"))

    fecha_emision = fecha_emision or date.today()

    # Resolver IDVendedor desde el email del vendedor.
    # CAVEAT: GET /api/ordenesventa/?id= NO devuelve el campo Vendedor
    # (validado 2026-05-06 con orden 2026154). Solo el listado de search
    # lo trae. Por eso aceptamos `vendedor_email_override` con prioridad
    # sobre lo que devuelva el detalle, para que el caller pueda pasar
    # el email obtenido del listado.
    vendedor_email = (
        vendedor_email_override
        or orden.get("Vendedor")
        or ""
    ).strip().upper()
    vendedor_email = VENDEDOR_REEMPLAZO.get(vendedor_email, vendedor_email)
    id_vendedor = _VENDEDOR_EMAIL_A_ID.get(vendedor_email)

    body = {
        "IdUsuarioAdicional": 0,
        "IdCliente": orden.get("IDPersona") or orden.get("IDCliente"),
        "FechaEmision": fecha_emision.isoformat(),
        "TipoFc": tipo_fc,
        "Modo": "E",
        "PuntoVenta": str(punto_venta_id),
        "Inventario": int(inventario_id),
        "FechaVencimiento": (
            fecha_emision + timedelta(days=DIAS_VENCIMIENTO_DEFAULT)
        ).isoformat(),
        "Items": items_body,
        "Tributos": None,
        "Observaciones": _observaciones_con_adenda(
            orden.get("Observaciones") or "", adenda
        ),
        "fceMiPYME": False,
        "Canal": "",
        "Pagos": None,
        "Descuento": "0",
        "Recargo": "0",
        "IDIntegracion": None,
        "IDVentaIntegracion": None,
        "CondicionVenta": condicion_venta_nombre,
        "IDTurno": None,
        "IDMoneda": id_moneda_item or ID_MONEDA_UYU,
        "TipoDevolucion": None,
        "RefExterna": str(id_orden),  # clave para anti-doble-facturación.
    }
    if id_vendedor is not None:
        body["IDVendedor"] = int(id_vendedor)
    return body


# =====================================================================
# Escritura — flujo de emisión
# =====================================================================

def crear_borrador(
    session: api_loader.ApiSession,
    body: dict,
) -> tuple[api_loader.ApiSession, int]:
    """POST /api/comprobantes/crear. Devuelve IDComprobante del borrador.

    Side effect importante: ya genera movimientos de stock y asientos
    contables. Si el run se interrumpe entre `crear` y `emitir_fe`, hay
    que llamar a `eliminar_borrador()` para revertir.
    """
    session, r = _post(session, "/api/comprobantes/crear", body)
    if r.status_code not in (200, 201):
        raise FacturadorError(
            f"crear: HTTP {r.status_code} | {r.text[:300]}"
        )
    payload = r.json()
    if isinstance(payload, int):
        return session, payload
    if isinstance(payload, dict):
        id_comp = payload.get("Id") or payload.get("id")
        if id_comp:
            return session, int(id_comp)
    raise FacturadorError(f"crear: respuesta inesperada: {payload!r}")


def emitir_fe(
    session: api_loader.ApiSession,
    id_borrador: int,
) -> tuple[api_loader.ApiSession, dict]:
    """GET /api/comprobantes/emitirFE?id=. Solicita CAE/CFE a DGI.

    Devuelve dict con CAE, Numero (FAC A-NNNNNNNN), FechaCAE,
    LinkPublico, FiscalUrl. **Esta operación es FISCAL — la factura
    queda legal y solo se anula con nota de crédito.**
    """
    session, r = _get(session, f"/api/comprobantes/emitirFE?id={id_borrador}")
    if r.status_code != 200:
        raise FacturadorError(
            f"emitirFE id={id_borrador}: HTTP {r.status_code} | {r.text[:300]}"
        )
    return session, r.json()


def obtener_pdf(
    session: api_loader.ApiSession,
    id_comprobante: int,
) -> tuple[api_loader.ApiSession, bytes]:
    """GET /api/comprobantes/obtenerPdf/?id=. Devuelve los bytes del PDF."""
    session, r = _get(session, f"/api/comprobantes/obtenerPdf/?id={id_comprobante}")
    if r.status_code != 200:
        raise FacturadorError(
            f"obtenerPdf id={id_comprobante}: HTTP {r.status_code} | {r.text[:200]}"
        )
    if r.content[:5] != b"%PDF-":
        raise FacturadorError(
            f"obtenerPdf id={id_comprobante}: respuesta no parece PDF binario"
        )
    return session, r.content


def cancelar_orden(
    session: api_loader.ApiSession,
    id_orden: int,
) -> api_loader.ApiSession:
    """POST /api/ordenesventa/Cancel?id=. Cancela una orden de venta.

    Uso clave en el pipeline post-facturación: cuando emitís la factura
    via API, Contabilium descuenta StockActual correctamente PERO no
    libera StockReservado (la reserva colgada de la orden). El "Libres"
    queda doble-descontado. Cancelar la orden libera la reserva sin
    tocar StockActual (que ya bajó solo).

    Como en errors.md (sesión 2026-05-06) está documentado, este endpoint
    es el HANDLER GENÉRICO de /api/ordenesventa/<algo>?id= — los nombres
    son decorativos. El subpath "Cancel" es el canónico de la doc oficial,
    lo usamos por claridad.

    Para que comisiones no pierda esta venta, ver la lógica de RefExterna
    en comisiones_data.py (sesión 2026-05-13).
    """
    session, r = _post(session, f"/api/ordenesventa/Cancel?id={id_orden}", body={})
    if r.status_code != 200:
        raise FacturadorError(
            f"Cancel orden {id_orden}: HTTP {r.status_code} | {r.text[:200]}"
        )
    return session


def eliminar_borrador(
    session: api_loader.ApiSession,
    id_borrador: int,
) -> api_loader.ApiSession:
    """DELETE /api/comprobantes/?id=. Solo válido para borradores no
    emitidos y no cobrados. Revierte movimientos de stock + asientos.

    Levanta BorradorYaEmitidoError si el comprobante tiene CAE asignado
    (chequea con un GET previo).
    """
    # Guard: confirmar que es borrador antes de borrar.
    session, r = _get(session, f"/api/comprobantes/?id={id_borrador}")
    if r.status_code != 200:
        raise FacturadorError(
            f"comprobante {id_borrador} no encontrado para eliminar: HTTP {r.status_code}"
        )
    comp = r.json()
    numero = str(comp.get("Numero") or "")
    cae = str(comp.get("Cae") or "").strip()
    if cae or not numero.endswith(SUFIJO_BORRADOR):
        raise BorradorYaEmitidoError(
            f"Comprobante {id_borrador} ya está emitido (Numero={numero}, "
            f"Cae={cae!r}). No se puede eliminar."
        )

    session, r = _delete(session, f"/api/comprobantes/?id={id_borrador}")
    if r.status_code not in (200, 204):
        raise FacturadorError(
            f"DELETE id={id_borrador}: HTTP {r.status_code} | {r.text[:200]}"
        )
    return session


# =====================================================================
# Pipeline de alto nivel
# =====================================================================

# =====================================================================
# facturarOV — factura la orden "desde la orden" (decisión 2026-12-07)
# =====================================================================

# Lo que `facturarOV` hace por su cuenta, medido en las facturas de prueba del
# 3/12/2026 (FAC A-00037087 y A-00037102): no recibe parámetros, así que solo
# se usa cuando lo que eligió quien factura coincide con esto.
CONDICION_VENTA_FACTURAR_OV = "30 cuenta corriente"
PUNTO_VENTA_FACTURAR_OV = 874
INVENTARIO_FACTURAR_OV = 832


def motivo_para_no_usar_facturar_ov(
    orden: dict,
    *,
    condicion_venta_nombre: str,
    punto_venta_id: int,
    inventario_id: int,
    tipo_fc: str = "FAC",
    fecha_emision: date | None = None,
    vendedor_email: str | None = None,
    adenda: str | None = None,
) -> str | None:
    """Por qué esta orden NO se puede facturar con `facturarOV`, o None si sí.

    `facturarOV` copia la orden tal cual y no acepta nada más: ni adenda, ni
    fecha, ni condición de venta, ni punto de venta, ni depósito, ni vendedor.
    Cualquier cosa que quien factura haya elegido distinta de lo que hace solo
    obliga a usar el camino de siempre (crear + emitirFE + cancelar).
    """
    if (adenda or "").strip():
        return "lleva adenda"
    exige = cliente_exige_adenda(str(orden.get("Comprador") or ""))
    if exige:
        return f"el cliente ({exige}) exige adenda"
    if (tipo_fc or "").upper() != "FAC":
        return f"el comprobante es {tipo_fc}, no FAC"
    if fecha_emision is not None and fecha_emision != date.today():
        return f"la fecha de emisión elegida es {fecha_emision.isoformat()}"
    if (orden.get("Estado") or "").strip() != "Pendiente":
        return f"la orden está {orden.get('Estado') or 'sin estado'}"
    nro = str(orden.get("NumeroOrden") or "").strip()
    if not nro.isdigit() or int(nro) <= 0:
        return "la orden no trae número"
    if (condicion_venta_nombre or "").strip().lower() != CONDICION_VENTA_FACTURAR_OV:
        return f"la condición de venta elegida es {condicion_venta_nombre}"
    if int(punto_venta_id) != PUNTO_VENTA_FACTURAR_OV:
        return f"el punto de venta elegido es {punto_venta_id}"
    if int(inventario_id) != INVENTARIO_FACTURAR_OV:
        return f"el depósito elegido es {inventario_id}"
    vend = (vendedor_email or orden.get("Vendedor") or "").strip().upper()
    if vend in VENDEDOR_REEMPLAZO:
        return f"el vendedor {vend} se reemplaza por {VENDEDOR_REEMPLAZO[vend]}"
    return None


def facturar_por_ov(
    session: api_loader.ApiSession,
    orden: dict,
) -> tuple[api_loader.ApiSession, dict]:
    """`GET /api/comprobantes/facturarOV?nro=<NumeroOrden>`: emite con CAE,
    deja la orden **Finalizada** con `IDComprobante` y libera la reserva.

    Es GET aunque escriba (como `emitirFE`); el mail de Contabilium decía POST
    y el POST da 405. `nro` es el NumeroOrden visible, no el ID interno.

    **Nunca se reintenta.** Si la respuesta no confirma la emisión (timeout,
    error, cuerpo raro) se relee la orden: con `IDComprobante` cargado, la
    factura existe y se devuelve; sin él, se levanta error. Un reintento a
    ciegas puede emitir dos facturas.
    """
    id_orden = orden.get("ID") or orden.get("Id") or orden.get("id")
    nro = int(str(orden.get("NumeroOrden")).strip())
    detalle = ""
    try:
        session, r = _get(session, f"/api/comprobantes/facturarOV?nro={nro}")
        detalle = f"HTTP {r.status_code} | {r.text[:300]}"
        if r.status_code == 200:
            try:
                data = r.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("CAE") and data.get("ID") and not data.get("Error"):
                # `nro` es el número visible: confirmar que la factura quedó
                # enlazada a ESTA orden (por ID interno) y no a otra.
                try:
                    session, orden_ok = obtener_orden(session, int(id_orden))
                    enlazado = int(orden_ok.get("IDComprobante") or 0)
                except Exception as exc_leer:
                    raise FacturadorError(
                        f"facturarOV emitió {data.get('Numero')} (ID {data.get('ID')}) "
                        f"para el número {nro}, pero no se pudo releer la orden "
                        f"{id_orden} para confirmar que es la suya ({exc_leer}). "
                        f"**No la vuelvas a emitir**: revisala en Contabilium."
                    )
                if enlazado != int(data.get("ID")):
                    raise FacturadorError(
                        f"facturarOV emitió {data.get('Numero')} (ID {data.get('ID')}) "
                        f"para el número {nro}, pero la orden {id_orden} quedó con "
                        f"IDComprobante={enlazado}. **No la vuelvas a emitir**: "
                        f"revisá en Contabilium a qué orden se le facturó."
                    )
                return session, _emision_desde_respuesta(data)
            if isinstance(data, dict) and data.get("Error"):
                detalle = f"Contabilium: {data.get('Error')}"
    except requests.RequestException as exc:
        detalle = f"sin respuesta ({exc})"

    # No sabemos si emitió: preguntarle a la orden, que facturarOV sí enlaza.
    try:
        session, orden2 = obtener_orden(session, int(id_orden))
    except Exception as exc_leer:
        raise FacturadorError(
            f"facturarOV no confirmó la factura de la orden {nro} ({detalle}) y "
            f"tampoco se pudo releer la orden ({exc_leer}). **No la vuelvas a "
            f"emitir** sin mirar antes en Contabilium si ya tiene factura."
        )
    id_comp = int(orden2.get("IDComprobante") or 0)
    if id_comp <= 0:
        raise FacturadorError(
            f"facturarOV no emitió la factura de la orden {nro}: {detalle}"
        )
    try:
        session, rc = _get(session, f"/api/comprobantes/?id={id_comp}")
        comp = rc.json() if rc.status_code == 200 else {}
    except Exception:
        comp = {}
    numero = str((comp or {}).get("Numero") or "")
    if not (comp or {}).get("Cae") or not numero or numero.endswith(SUFIJO_BORRADOR):
        # Enlazada no es lo mismo que emitida: sin CAE no se da por hecha.
        raise FacturadorError(
            f"facturarOV no confirmó la factura de la orden {nro} ({detalle}). La "
            f"orden quedó enlazada al comprobante {id_comp} pero no se pudo "
            f"confirmar que tenga CAE (número {numero or 'desconocido'}). "
            f"**Estado desconocido: revisalo en Contabilium antes de hacer nada.**"
        )
    return session, {
        "ID": id_comp,
        "CAE": comp.get("Cae"),
        "Numero": comp.get("Numero"),
        "FiscalUrl": "",
        "LinkPublico": "",
        "FechaCAE": None,
    }


def _emision_desde_respuesta(data: dict) -> dict:
    return {
        "ID": data.get("ID"),
        "CAE": data.get("CAE"),
        "Numero": data.get("Numero"),
        "FiscalUrl": data.get("FiscalUrl"),
        "LinkPublico": data.get("LinkPublico"),
        "FechaCAE": data.get("FechaCAE"),
    }


def facturar_orden(
    session: api_loader.ApiSession,
    id_orden: int,
    condicion_venta_nombre: str,
    punto_venta_id: int,
    inventario_id: int,
    *,
    tipo_fc: str = "FAC",
    fecha_emision: date | None = None,
    vendedor_email: str | None = None,
    adenda: str | None = None,
    usar_facturar_ov: bool = True,
) -> tuple[api_loader.ApiSession, dict]:
    """Pipeline completo: trae orden → mapea body → crea borrador →
    emite CAE. Devuelve dict con id_borrador + datos de emisión.

    Args:
      vendedor_email: email del vendedor que aparece en el listado de
        órdenes (`/search`). El detalle (`/?id=`) NO lo trae, así que
        el caller debe pasarlo desde el listado para que se mapee a
        `IDVendedor` correctamente. Si es None y el detalle tampoco
        lo trae, Contabilium asigna el vendedor del API key (admin).

    Si falla `emitir_fe`, intenta limpiar el borrador automáticamente
    (best effort — si la limpieza también falla, deja el id en el error
    para que el caller lo limpie manualmente).
    """
    session, orden = obtener_orden(session, id_orden)
    if (orden.get("IDComprobante") or 0) > 0:
        raise OrdenNoFacturableError(
            f"Orden {id_orden} ya facturada vía UI web "
            f"(IDComprobante={orden.get('IDComprobante')})."
        )

    # Armar el body aunque se vaya por facturarOV: valida items, IVA y
    # vendedor igual que siempre, y si algo está mal frena acá, antes de emitir.
    body = mapear_orden_a_body_crear(
        orden,
        condicion_venta_nombre=condicion_venta_nombre,
        punto_venta_id=punto_venta_id,
        inventario_id=inventario_id,
        tipo_fc=tipo_fc,
        fecha_emision=fecha_emision,
        vendedor_email_override=vendedor_email,
        adenda=adenda,
    )

    # Decisión 2026-12-07 (opción C): facturarOV siempre que se pueda; el
    # camino de siempre solo para lo que facturarOV no sabe hacer (adenda,
    # otra fecha, otra condición/punto de venta/depósito, vendedor reemplazado).
    motivo_camino_viejo = None
    if usar_facturar_ov:
        motivo_camino_viejo = motivo_para_no_usar_facturar_ov(
            orden,
            condicion_venta_nombre=condicion_venta_nombre,
            punto_venta_id=punto_venta_id,
            inventario_id=inventario_id,
            tipo_fc=tipo_fc,
            fecha_emision=fecha_emision,
            vendedor_email=vendedor_email,
            adenda=adenda,
        )
        if motivo_camino_viejo is None and (
            (body.get("Observaciones") or "").strip()
            != (orden.get("Observaciones") or "").strip()
        ):
            # facturarOV copia las Observaciones de la orden tal cual: sin
            # sacar los sellos internos de Contabilium (el de anulación salió
            # impreso en una factura) ni agregar el machete de cuentas. Si la
            # app las corrige, la corrección manda.
            motivo_camino_viejo = "las observaciones de la orden necesitan corrección"
        if motivo_camino_viejo is None:
            session, emision = facturar_por_ov(session, orden)
            return session, {
                "id_borrador": emision.get("ID"),
                "id_comprobante": emision.get("ID"),
                "id_orden": id_orden,
                "cae": emision.get("CAE"),
                "numero": emision.get("Numero"),
                "fiscal_url": emision.get("FiscalUrl"),
                "link_publico": emision.get("LinkPublico"),
                "fecha_cae": emision.get("FechaCAE"),
                # La orden NO se cancela: queda Finalizada y la reserva ya
                # se liberó al facturar.
                "orden_cancelada": False,
                "orden_cancel_error": None,
                "via": "facturarOV",
                "motivo_camino_viejo": None,
            }
    else:
        motivo_camino_viejo = "facturarOV desactivado"

    session, id_borrador = crear_borrador(session, body)

    try:
        session, emision = emitir_fe(session, id_borrador)
    except Exception as exc_emitir:
        # Borrador creado pero emisión falló: intentar limpiar.
        try:
            session = eliminar_borrador(session, id_borrador)
            raise FacturadorError(
                f"emitir_fe falló para borrador {id_borrador}, borrador eliminado. "
                f"Error original: {exc_emitir}"
            ) from exc_emitir
        except Exception as exc_cleanup:
            raise FacturadorError(
                f"emitir_fe falló para borrador {id_borrador} Y cleanup también "
                f"falló — borrador queda colgado, eliminar manualmente. "
                f"Original: {exc_emitir}. Cleanup: {exc_cleanup}"
            ) from exc_emitir

    # Cancelar la orden tras emisión exitosa. Esto libera el
    # StockReservado, que el bug del API de Contabilium no toca al
    # facturar (sí descuenta StockActual, pero deja la reserva
    # colgada — Gabi reportó "Libres baja doble"). Ver feedback
    # 2026-05-13 + decisión de pivotear comisiones a RefExterna.
    #
    # Best effort: si Cancel falla, NO romper. La factura ya está
    # emitida con CAE válido. Solo registramos el error en el dict
    # para que el caller pueda mostrarlo y eventualmente cancelar
    # manualmente desde Contabilium.
    #
    # Si la orden YA estaba cancelada (se la canceló a mano justamente para
    # liberar la reserva y poder emitir), no hay nada que cancelar: la reserva
    # ya está libre. Cancelar de nuevo solo agregaría un error confuso al
    # resultado de una emisión que salió bien.
    ya_estaba_cancelada = (orden.get("Estado") or "").strip() == "Cancelada"
    orden_cancelada = ya_estaba_cancelada
    orden_cancel_error: str | None = None
    if not ya_estaba_cancelada:
        try:
            session = cancelar_orden(session, id_orden)
            orden_cancelada = True
        except Exception as exc_cancel:
            orden_cancel_error = str(exc_cancel)

    return session, {
        "id_borrador": id_borrador,
        "id_comprobante": id_borrador,  # mismo id, ya con CAE.
        "id_orden": id_orden,
        "cae": emision.get("CAE"),
        "numero": emision.get("Numero"),
        "fiscal_url": emision.get("FiscalUrl"),
        "link_publico": emision.get("LinkPublico"),
        "fecha_cae": emision.get("FechaCAE"),
        "orden_cancelada": orden_cancelada,
        "orden_cancel_error": orden_cancel_error,
        "via": "crear",
        "motivo_camino_viejo": motivo_camino_viejo,
    }
