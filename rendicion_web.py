"""
rendicion_web.py — Alta de recibos vía los endpoints INTERNOS del Contabilium web.

La API pública (`POST /api/comprobantes/cobrar`) NO puede imputar una Nota de
Crédito en un recibo: solo aplica plata a una factura (probado en vivo, la NC
queda flotando y el asiento no balancea). El Contabilium web SÍ lo hace, con
endpoints internos con sesión (`cobranzase.aspx`). Este módulo los replica para
el único caso que la API pública no cubre: **el recibo que imputa factura + NC**
(descuento comercial 10%). Validado en vivo 2026-07-09 (recibo 13345: factura y
NC quedaron en saldo 0).

⚠️ Endpoints NO documentados ni soportados por Contabilium: pueden cambiar sin
aviso y romper esto. Por eso el caller (`rendicion_ejecutor`) SIEMPRE
auto-verifica los saldos después de escribir (factura→0, NC→0) y, si algo quedó
mal, avisa para revertir a mano.

Auth: la app se loguea con usuario+contraseña de Contabilium (`login()`, POST a
internalapi.contabilium.com/api/login) y obtiene la sesión sola — Valeria escribe
sus credenciales una vez, sin pegar cookies. El token dura ~20h; si vence, se
reconecta. Ver `reference_contabilium_cobranza_web_interna` para la receta.

El `sessionId` que hilvana el borrador server-side lo genera el cliente (un GUID).
"""

from __future__ import annotations

import re
import uuid

import requests

BASE = "https://app.contabilium.com.uy"

# Contabilium separó el login por país (2026-10). Antes alcanzaba con el host
# genérico `internalapi.contabilium.com` + `{"country": "uy"}`; ahora ese host
# es el de ARGENTINA y para `country=uy` devuelve
# `HTTP 400 {"code": "CONNECTION_EXCEPTION"}` — un error que no dice nada y que
# nos costó una semana (parecía la contraseña de Valeria). Los hosts salen del
# bundle de la pantalla de login (`/v3/static/js/main.*.chunk.js`,
# constantes `REACT_APP_BASE*`). Verificado 2026-10-13: con credenciales
# inventadas, el host UY contesta `{"code":"login_credentials"}` (o sea evalúa
# de verdad) y el genérico sigue con CONNECTION_EXCEPTION.
INTERNALAPI_POR_PAIS = {
    "uy": "https://internalapi.contabilium.com.uy",
    "ar": "https://internalapi.contabilium.com",
    "cl": "https://internalapi.contabilium.cl",
    "py": "https://internalapi.contabilium.com.py",
}
INTERNALAPI = INTERNALAPI_POR_PAIS["uy"]
TIMEOUT = 40

# Constantes de Suprabond (extraídas de recibos/cobranzas reales).
IDPUNTOVENTA = "874"
IDCAJA_EFECTIVO = "824"
IDMONEDA_UYU = "794"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


class WebError(Exception):
    """Falla al hablar con los endpoints internos del Contabilium web."""


class CookieExpirada(WebError):
    """La sesión venció o es inválida (hay que reconectar)."""


class LoginError(WebError):
    """Falló el login (usuario/contraseña incorrectos o servicio caído)."""


class BloqueoRed(WebError):
    """Contabilium (Cloudflare) rechazó la conexión ANTES de mirar las
    credenciales: el servidor desde donde corre la app está bloqueado.

    Se separa de `LoginError` a propósito: mandar a re-tipear la contraseña
    cuando el problema es el bloqueo de red manda a arreglar lo que no está
    roto (le pasó a Valeria el 2026-10-09)."""


def _mensaje_del_server(r) -> str:
    """Saca el texto que devolvió Contabilium, sea JSON o HTML, acotado.

    Nunca incluye lo que mandamos (la contraseña), solo la RESPUESTA."""
    txt = (r.text or "").strip()
    if not txt:
        return ""
    try:
        j = r.json()
    except ValueError:
        j = None
    if isinstance(j, dict):
        for k in ("message", "Message", "error", "Error", "error_description",
                  "mensaje", "Mensaje", "detail", "title"):
            v = j.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()[:300]
        return str(j)[:300]
    if isinstance(j, str) and j.strip():
        return j.strip()[:300]
    if txt.startswith("<"):  # HTML (página de bloqueo / error)
        plano = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt)).strip()
        return plano[:300]
    return txt[:300]


def _parece_bloqueo(r) -> bool:
    """¿El server ni llegó a evaluar las credenciales? (Cloudflare / WAF)"""
    ctype = (r.headers.get("Content-Type") or "").lower()
    es_html = "text/html" in ctype or (r.text or "").lstrip().startswith("<")
    if r.status_code in (403, 429, 503, 520, 521, 522, 525, 1020):
        return True
    # Un 4xx que contesta HTML en vez de JSON no es una respuesta de la API.
    return es_html and r.status_code != 200


def login(email: str, password: str, country: str = "uy") -> str:
    """Se loguea en Contabilium con usuario+contraseña y devuelve el string de
    cookie de sesión listo para las llamadas del web (`Secure-1CBL` + `ASP.NET_SessionId`).

    Reemplaza el pegado manual de cookies: la app pide las credenciales una vez y
    llama a esto. Flujo (reverse-engineered de login.har 2026-07-09):
      1. POST internalapi.contabilium.com/api/login {email, password, country} →
         devuelve {"jwt": <token>} (el frontend lo usa como cookie Secure-1CBL).
      2. Se golpea una página .aspx con ese JWT para que el server cree el
         ASP.NET_SessionId (estado de sesión server-side).
    Lanza LoginError si las credenciales son inválidas.
    """
    if not (email or "").strip() or not (password or ""):
        raise LoginError("Falta usuario o contraseña.")
    s = requests.Session()
    s.headers.update({"User-Agent": _UA})
    base = INTERNALAPI_POR_PAIS.get((country or "").lower(), INTERNALAPI)
    try:
        r = s.post(f"{base}/api/login",
                   json={"email": email.strip(), "password": password, "country": country},
                   headers={"Content-Type": "application/json"}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise WebError(f"login: error de red: {e}") from e
    detalle = _mensaje_del_server(r)
    if _parece_bloqueo(r):
        raise BloqueoRed(
            f"Contabilium rechazó o no respondió la conexión desde el "
            f"servidor de la app (HTTP {r.status_code}) — **no es tu usuario "
            "ni tu contraseña**. Puede ser el filtro de red (Cloudflare) o el "
            f"servicio caído. Avisale a Mariano. Respuesta: {detalle or '(sin texto)'}"
        )
    if r.status_code != 200:
        try:
            codigo = ((r.json() or {}).get("code") or "").lower()
        except ValueError:
            codigo = ""
        if codigo == "login_credentials":
            raise LoginError("Usuario o contraseña incorrectos.")
        raise LoginError(
            f"No se pudo iniciar sesión (HTTP {r.status_code}). "
            f"Contabilium respondió: {detalle or '(sin texto)'}"
        )
    # Un 200 quiere decir que Contabilium ACEPTÓ el usuario y la contraseña (con
    # credenciales malas contesta 400 `login_credentials`, ver arriba). Desde
    # 2026-12 ya no devuelve `{"jwt": ...}` en el cuerpo: contesta `[]` y deja la
    # sesión en cookies (la web llama con `credentials: "include"` y después lee
    # la cookie `CBL-Profile`). Antes eso caía en "usuario o contraseña
    # incorrectos" y mandaba a Valeria a re-tipear una contraseña que estaba bien.
    jwt = _jwt_del_cuerpo(r)
    if jwt:
        # Formato viejo: el JWT es la cookie Secure-1CBL en el dominio del app.
        s.cookies.set("Secure-1CBL", jwt, domain="app.contabilium.com.uy")
    elif not len(s.cookies):
        raise LoginError(
            "Contabilium aceptó el usuario y la contraseña, pero no devolvió la "
            "sesión (ni en la respuesta ni en cookies) — **no es tu contraseña**. "
            f"Avisale a Mariano. Contabilium respondió: {detalle or '(vacío)'}"
        )
    # Con la sesión puesta, pegarle a una página .aspx hace que el server
    # devuelva el ASP.NET_SessionId (estado de sesión server-side).
    try:
        s.get(f"{BASE}/cobranzase.aspx", timeout=TIMEOUT)
    except requests.RequestException as e:
        raise WebError(f"login: no se pudo abrir la sesión: {e}") from e
    cookie = _cookie_de_sesion(jwt, s.cookies)
    # Probar la sesión acá y no en el primer recibo: si Contabilium vuelve a
    # cambiar el formato, que lo diga al conectar y con el motivo real.
    ok, msg = verificar_cookie(cookie)
    if not ok:
        raise LoginError(
            "Contabilium aceptó el usuario y la contraseña, pero la sesión no "
            f"abrió — **no es tu contraseña**. Avisale a Mariano. Detalle: {msg}"
        )
    return cookie


def _jwt_del_cuerpo(r) -> str | None:
    """El `jwt` del cuerpo del login, si viene (formato hasta 2026-11).
    Desde 2026-12 el cuerpo es `[]`: no es un error, la sesión va en cookies."""
    try:
        j = r.json()
    except ValueError:
        return None
    if isinstance(j, dict) and isinstance(j.get("jwt"), str) and j["jwt"].strip():
        return j["jwt"].strip()
    return None


def _cookie_de_sesion(jwt: str | None, jar) -> str:
    """Arma el header Cookie para las llamadas al web con TODO lo que dejó el
    login (sin depender de cómo se llame cada cookie: el nombre ya cambió una
    vez). Si vino el JWT en el cuerpo, va como `Secure-1CBL` primero."""
    partes: list[str] = []
    vistos: set[str] = set()
    if jwt:
        partes.append(f"Secure-1CBL={jwt}")
        vistos.add("Secure-1CBL")
    for c in jar:
        if c.name in vistos or c.value is None:
            continue
        vistos.add(c.name)
        partes.append(f"{c.name}={c.value}")
    return "; ".join(partes)


# ---------------------------------------------------------------------
# Diagnóstico del login (2026-10-13)
# ---------------------------------------------------------------------
# El login empezó a devolver `HTTP 400 {"code": "CONNECTION_EXCEPTION",
# "message": null}` para TODOS los usuarios (probado con dos cuentas
# distintas), así que no son las credenciales: cambió algo del lado de
# Contabilium. No hay captura del request que manda el navegador, y desde
# el entorno de desarrollo Cloudflare bloquea por IP, así que no se puede
# probar una hipótesis sin desplegar. Esto prueba las variantes plausibles
# de una sola corrida y dice cuál devuelve el `jwt`, en vez de pushear una
# adivinanza por vez (cada deploy cuesta un Reboot y una vuelta con quien
# usa la app).
#
# Nunca registra lo que mandamos (ahí va la contraseña): solo la respuesta.

_HEADERS_NAVEGADOR = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9",
    "Origin": BASE,
    "Referer": f"{BASE}/",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

# (nombre, url, country, headers extra). El primero es exactamente lo que
# hace `login()` hoy: sirve de línea de base.
VARIANTES_LOGIN = [
    ("actual (como está hoy)", f"{INTERNALAPI}/api/login", "uy", {}),
    ("+ headers de navegador", f"{INTERNALAPI}/api/login", "uy", _HEADERS_NAVEGADOR),
    ("host viejo (Argentina)", f"{INTERNALAPI_POR_PAIS['ar']}/api/login", "uy", {}),
]


def diagnosticar_login(email: str, password: str) -> list[dict]:
    """Prueba las variantes del login y devuelve qué contestó cada una.

    Corta en la primera que devuelve `jwt` (no sigue golpeando el servicio).
    Cada item: {variante, url, country, status, jwt (bool), respuesta}.
    """
    if not (email or "").strip() or not (password or ""):
        raise LoginError("Falta usuario o contraseña.")
    salida = []
    for nombre, url, country, extra in VARIANTES_LOGIN:
        h = {"User-Agent": _UA, "Content-Type": "application/json"}
        h.update(extra)
        item = {"variante": nombre, "url": url, "country": country,
                "status": None, "jwt": False, "respuesta": ""}
        try:
            r = requests.post(url, json={"email": email.strip(),
                                         "password": password,
                                         "country": country},
                              headers=h, timeout=TIMEOUT)
        except requests.RequestException as e:
            item["respuesta"] = f"error de red: {type(e).__name__}"
            salida.append(item)
            continue
        item["status"] = r.status_code
        item["respuesta"] = _mensaje_del_server(r) or "(sin texto)"
        try:
            item["jwt"] = bool((r.json() or {}).get("jwt"))
        except (ValueError, AttributeError):
            item["jwt"] = False
        salida.append(item)
        if item["jwt"]:
            break
    return salida


def _headers(cookie: str) -> dict:
    return {
        "Content-Type": "application/json; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": _UA,
        "Origin": BASE,
        "Referer": f"{BASE}/cobranzase.aspx",
        "Cookie": cookie.strip(),
    }


def _post(cookie: str, path: str, body: dict) -> dict:
    """POST a un page-method y devuelve el JSON. Detecta cookie vencida.

    Los page-methods de ASP.NET devuelven `{"d": ...}`. Si la sesión venció, el
    server responde con un redirect/HTML de login (no JSON) o un 401/403.
    """
    if not cookie or not cookie.strip():
        raise CookieExpirada("No hay cookie de Contabilium configurada.")
    try:
        r = requests.post(BASE + path, headers=_headers(cookie), json=body,
                          timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException as e:
        raise WebError(f"{path}: error de red: {e}") from e
    if r.status_code in (401, 403) or 300 <= r.status_code < 400:
        raise CookieExpirada(
            f"{path}: la sesión de Contabilium venció o fue rechazada "
            f"(HTTP {r.status_code}). Volvé a conectarte (usuario y contraseña)."
        )
    if r.status_code != 200:
        raise WebError(f"{path}: HTTP {r.status_code}: {r.text[:200]}")
    txt = (r.text or "").lstrip()
    if txt.startswith("<"):  # HTML = redirect a login ⇒ sesión caída
        raise CookieExpirada(
            f"{path}: respondió HTML en vez de JSON — la sesión venció o "
            "Contabilium bloqueó la conexión. Volvé a conectarte."
        )
    try:
        return r.json()
    except ValueError as e:
        raise WebError(f"{path}: respuesta no-JSON: {r.text[:200]}") from e


# =====================================================================
# Lecturas (sin escribir) — sirven para validar la cookie y prellenar
# =====================================================================

def obtener_ultimo_nro_recibo(cookie: str) -> str:
    """Próximo nº de recibo (RC) del punto de venta. Read-only."""
    j = _post(cookie, "/common.aspx/obtenerUltimoNroRecibo",
              {"tipoComprobante": "RC", "idPunto": int(IDPUNTOVENTA), "modo": ""})
    return j.get("d")


def obtener_comprobantes_pendientes(cookie: str, id_persona) -> list[dict]:
    """Comprobantes pendientes (facturas + NC) de un cliente. Read-only."""
    j = _post(cookie, "/cobranzase.aspx/obtenerComprobantesPendientes",
              {"id": int(id_persona), "idCobranza": 0})
    return j.get("d") or []


def obtener_cheques_disponibles(cookie: str, id_moneda: int = 794) -> list[dict]:
    """Cheques precargados disponibles para imputar (valores en cartera).
    Cada uno: {ID (id interno), Codigo (nº de cheque), Nombre, Importe, ...}."""
    j = _post(cookie, "/common.aspx/obtenerChequesCobranzas",
              {"EsPropio": False, "idMoneda": int(id_moneda)})
    return j.get("d") or []


def buscar_idcheque(cookie: str, nro_cheque: str, id_moneda: int = 794) -> str | None:
    """Busca el id interno (`idcheque`) de un cheque precargado por su NÚMERO.

    Contabilium referencia el cheque en el recibo por su id interno, no por el
    número; hay que resolverlo con `obtenerChequesCobranzas` matcheando `Codigo`.
    Devuelve el ID (str) o None si el cheque no está precargado.
    """
    objetivo = re.sub(r"\D", "", str(nro_cheque or ""))
    if not objetivo:
        return None
    for ch in obtener_cheques_disponibles(cookie, id_moneda):
        cod = re.sub(r"\D", "", str(ch.get("Codigo") or ""))
        if cod and cod == objetivo:
            return str(ch.get("ID"))
    return None


def verificar_cookie(cookie: str) -> tuple[bool, str]:
    """Chequea que la cookie autentique, con una llamada read-only barata.
    Devuelve (ok, mensaje)."""
    try:
        obtener_ultimo_nro_recibo(cookie)
        return True, "Cookie válida."
    except CookieExpirada as e:
        return False, str(e)
    except WebError as e:
        return False, f"No se pudo validar la cookie: {e}"


# =====================================================================
# Escritura del recibo (factura + NC)
# =====================================================================

def crear_recibo_con_nc(
    cookie: str,
    *,
    id_persona,
    id_factura,
    nombre_factura: str,
    saldo_factura: float,
    id_nc,
    total_nc: float,
    importe_efectivo: float,
    importe_cheque: float = 0.0,
    nro_cheque: str = "",
    idcheque: str = "",
    fecha_ddmmyyyy: str,
) -> dict:
    """Crea un recibo que imputa la factura (+) y la NC (−), cobrando en efectivo
    y/o cheque. Replica el flujo del web: clearInFo → agregarItem×2 → agregarForma
    → guardar. Devuelve {ok, id_recibo, nro_recibo, pasos}.

    Las formas de pago deben sumar el neto (factura − NC); eso lo calcula el
    caller (`rendicion_ejecutor`), acá solo se imputa lo recibido. Lanza
    WebError/CookieExpirada si algo falla (el caller revierte / avisa).
    """
    sid = str(uuid.uuid4())
    pasos: list[str] = []

    _post(cookie, "/cobranzase.aspx/clearInFo", {"sessionId": sid})
    pasos.append("clearInFo OK")

    _post(cookie, "/cobranzase.aspx/agregarItem", {
        "sessionId": sid, "id": 0, "idComprobante": str(id_factura),
        "comprobante": nombre_factura,
        "importe": str(round(saldo_factura, 2)), "saldo": str(round(saldo_factura, 2)),
        "idMonedaCobranza": IDMONEDA_UYU, "idMonedaDefecto": IDMONEDA_UYU,
        "tipoDeCambio": "1",
    })
    pasos.append(f"agregarItem factura +{saldo_factura:,.2f} OK")

    _post(cookie, "/cobranzase.aspx/agregarItem", {
        "sessionId": sid, "id": 0, "idComprobante": str(id_nc),
        "comprobante": f"NCF (Saldo: UYU -{total_nc:,.2f})",
        "importe": str(round(-total_nc, 2)), "saldo": str(round(-total_nc, 2)),
        "idMonedaCobranza": IDMONEDA_UYU, "idMonedaDefecto": IDMONEDA_UYU,
        "tipoDeCambio": "1",
    })
    pasos.append(f"agregarItem NC -{total_nc:,.2f} OK")

    if importe_cheque and importe_cheque > 0:
        # El cheque precargado se referencia por su id interno (idcheque), que el
        # caller resolvió con buscar_idcheque; el número va en nroRef.
        _post(cookie, "/cobranzase.aspx/agregarForma", {
            "sessionId": sid, "id": 0, "forma": "Cheque", "nroRef": nro_cheque or "",
            "importe": str(round(importe_cheque, 2)), "idcheque": str(idcheque or ""),
            "idBanco": "", "idNotaCredito": "", "idCaja": "", "fecha": fecha_ddmmyyyy,
            "importeBrutoNC": "0", "idComprobanteAsociado": "0", "ComprobanteAsociado": "",
        })
        pasos.append(f"agregarForma cheque {importe_cheque:,.2f} (nº {nro_cheque}, idcheque {idcheque}) OK")

    if importe_efectivo and importe_efectivo > 0:
        _post(cookie, "/cobranzase.aspx/agregarForma", {
            "sessionId": sid, "id": 0, "forma": "Efectivo", "nroRef": "",
            "importe": str(round(importe_efectivo, 2)), "idcheque": "", "idBanco": "",
            "idNotaCredito": "", "idCaja": IDCAJA_EFECTIVO, "fecha": fecha_ddmmyyyy,
            "importeBrutoNC": "0", "idComprobanteAsociado": "0", "ComprobanteAsociado": "",
        })
        pasos.append(f"agregarForma efectivo {importe_efectivo:,.2f} OK")

    nro = obtener_ultimo_nro_recibo(cookie)
    g = _post(cookie, "/cobranzase.aspx/guardar", {
        "sessionId": sid, "id": 0, "idPersona": int(id_persona), "tipo": "RC",
        "fecha": fecha_ddmmyyyy, "idPuntoVenta": IDPUNTOVENTA, "modo": "T",
        "nroComprobante": nro, "obs": "", "idMoneda": IDMONEDA_UYU,
        "tipoDeCambio": "1", "sobranteACuenta": False,
    })
    id_recibo = g.get("d")
    pasos.append(f"guardar OK: recibo {nro} (id {id_recibo})")
    if not id_recibo:
        raise WebError(f"guardar no devolvió id de recibo: {g}")
    return {"ok": True, "id_recibo": id_recibo, "nro_recibo": nro, "pasos": pasos,
            "session_id": sid, "fecha": fecha_ddmmyyyy, "id_persona": int(id_persona)}


# =====================================================================
# Envío del recibo por mail al cliente
# =====================================================================
#
# El web NO manda el recibo dentro de `guardar`: lo hace el navegador después,
# en dos pasos más (`/js/views/cobranzas.js`, leído 2026-11-20):
#   guardar → generarPDF (devuelve el nombre del PDF)
#           → si el input oculto `hdnEnvioCR` vale "1" (la opción "envío
#             automático de recibos" de la cuenta): EnviarCobranzaAutomaticamente
#             {idCobranza, nombre: <ese PDF>}.
# Hasta el 2026-11-20 la app cortaba en `guardar`, así que los recibos con NC
# que creaba nunca le llegaban al cliente — mientras la NC (creada por la API
# pública) sí. Lo reportó Valeria por un cliente de Mario.

_RE_ENVIO_CR = re.compile(r"<input[^>]*hdnEnvioCR[^>]*>", re.I)
_RE_VALUE = re.compile(r"""value\s*=\s*["']([^"']*)["']""", re.I)


def envio_automatico_activado(cookie: str) -> bool | None:
    """Lee si la cuenta tiene activado el envío automático de recibos, igual que
    el navegador: el `hdnEnvioCR` de `cobranzase.aspx`. Devuelve True/False, o
    None si no se pudo leer (no se adivina)."""
    try:
        r = requests.get(f"{BASE}/cobranzase.aspx", headers=_headers(cookie),
                         timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException as e:
        raise WebError(f"cobranzase.aspx: error de red: {e}") from e
    if r.status_code != 200:
        raise CookieExpirada(f"cobranzase.aspx: HTTP {r.status_code} (sesión vencida?)")
    tag = _RE_ENVIO_CR.search(r.text or "")
    if not tag:
        return None
    val = _RE_VALUE.search(tag.group(0))
    if not val:
        return None
    return val.group(1).strip() == "1"


def enviar_recibo_por_mail(
    cookie: str,
    *,
    session_id: str,
    id_recibo,
    id_persona,
    fecha_ddmmyyyy: str,
    nro_recibo: str,
) -> list[str]:
    """Replica lo que hace el navegador después de `guardar`: genera el PDF del
    recibo y le pide a Contabilium que lo mande por mail al cliente. Reusa el
    `sessionId` del recibo recién guardado (no hace un clearInFo nuevo).

    Devuelve los pasos. Lanza WebError si falla algún paso. OJO: el endpoint de
    envío contesta `{"d": null}` aunque ande, así que esto confirma que el
    pedido se hizo, no que el mail llegó.
    """
    pasos: list[str] = []
    pdf = _post(cookie, "/cobranzase.aspx/generarPDF", {
        "sessionId": session_id, "id": int(id_recibo), "idPersona": int(id_persona),
        "tipo": "RC", "fecha": fecha_ddmmyyyy, "idPuntoVenta": IDPUNTOVENTA,
        "modo": "T", "nroComprobante": nro_recibo, "obs": "",
        "idMoneda": IDMONEDA_UYU,
    })
    nombre = pdf.get("d")
    if not nombre:
        raise WebError(f"generarPDF no devolvió el nombre del PDF: {pdf}")
    pasos.append(f"PDF del recibo generado ({nombre})")
    _post(cookie, "/cobranzase.aspx/EnviarCobranzaAutomaticamente",
          {"idCobranza": int(id_recibo), "nombre": str(nombre)})
    pasos.append("Envío por mail al cliente pedido a Contabilium")
    return pasos
