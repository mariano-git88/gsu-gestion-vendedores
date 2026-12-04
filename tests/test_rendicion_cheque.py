"""
test_rendicion_cheque.py — Opción 2 del Nº de cheque (decisión Valeria 2026-07-08).

El Nº de cheque NO es obligatorio en la planilla: Valeria lo confirma al
ejecutar, con el cheque a la vista. Esto verifica que:
  1. El simulador NO manda a REVISAR una fila con cheque sin número (si el
     monto cuadra, queda OK y ejecutable).
  2. El ejecutor (write path) RECHAZA imputar un cheque sin número — red de
     seguridad para que nunca se escriba un cheque no referenciable.

Se corre sin API ni pytest:  python3 tests/test_rendicion_cheque.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rendicion
import rendicion_ejecutor
import rendicion_web


def _indice_una_factura(numero, total):
    comp = {"id": 999, "numero": numero, "total": total,
            "id_cliente": 1, "razon_social": "CLIENTE", "tipo": "FAC"}
    return {"fuerte": {rendicion._norm_factura(numero): [comp]}, "sufijo": {}}


def test_simulador_no_bloquea_cheque_sin_numero():
    """Cheque sin número + monto que cuadra (90%) → OK y ejecutable, con nota."""
    idx = _indice_una_factura("A-00033576", 7026.44)
    fila = rendicion.FilaCobranza(
        fila_excel=6, fecha=None, nro_recibo="1", nro_cliente="6489",
        facturas=["A-00033576"], descuento_flag=True, nro_cheque="",
        observaciones="", efectivo=0.0, cheque=6324.0, total_recibo=6324.0,
    )
    res = rendicion.analizar_fila(fila, idx)
    assert res.estado == rendicion.ESTADO_OK, (res.estado, res.motivos)
    assert res.es_ejecutable, "debería poder ejecutarse (el nº se ingresa al confirmar)"
    assert any("se ingresa al confirmar" in m for m in res.motivos), res.motivos
    # y params_ejecucion trae el nro_cheque vacío (la UI lo completa)
    assert res.params_ejecucion()["nro_cheque"] == ""


def _plan(cobro_cheque, nro_cheque):
    return rendicion_ejecutor.PlanEjecucion(
        id_factura=1, numero_factura="A-1", neto_factura=100.0,
        total_con_iva=122.0, saldo_actual=122.0, aplica_nc=False,
        nc_neto=0.0, nc_con_iva=0.0, cobro_efectivo=0.0,
        cobro_cheque=cobro_cheque, nro_cheque=nro_cheque, body_nc=None,
        body_cobro={"Id": 1, "Pagos": []},
    )


def test_ejecutor_rechaza_cheque_sin_numero():
    """ejecutar(dry_run=False) con cheque y sin número → NO escribe, error claro."""
    plan = _plan(cobro_cheque=6324.0, nro_cheque="")
    # session=None es seguro: el guard retorna ANTES de tocar la red.
    _, res = rendicion_ejecutor.ejecutar(None, plan, dry_run=False)
    assert res.ok is False
    assert res.error and "cheque" in res.error.lower(), res.error


def test_ejecutor_dryrun_no_escribe_igual():
    """dry_run siempre es preview (ok=True), aunque falte el número."""
    plan = _plan(cobro_cheque=6324.0, nro_cheque="")
    _, res = rendicion_ejecutor.ejecutar(None, plan, dry_run=True)
    assert res.ok is True and res.dry_run is True


def test_ejecutor_nc_requiere_cookie():
    """Caso con NC vía híbrido (NC por API + recibo por web): SIN cookie no
    ejecuta ni crea NC. El guard corta antes de tocar la red (session=None)."""
    plan = rendicion_ejecutor.PlanEjecucion(
        id_factura=1, numero_factura="A-1", neto_factura=100.0,
        total_con_iva=122.0, saldo_actual=122.0, aplica_nc=True,
        nc_neto=10.0, nc_con_iva=12.2, cobro_efectivo=109.8,
        cobro_cheque=0.0, nro_cheque="", body_nc={"x": 1},
        body_cobro={"Id": 1}, id_cliente=555,
    )
    _, res = rendicion_ejecutor.ejecutar(None, plan, dry_run=False, cookie=None)
    assert res.ok is False
    assert res.id_nc is None, "sin conexión no debe crear NC"
    assert "conectate" in (res.error or "").lower(), res.error


def test_web_cookie_vacia_no_toca_red():
    """verificar_cookie('') devuelve (False, ...) sin salir a la red."""
    ok, msg = rendicion_web.verificar_cookie("")
    assert ok is False and "cookie" in msg.lower(), (ok, msg)


def test_ejecutor_cheque_no_precargado_no_crea_nc():
    """Cheque + NC: si el cheque NO está precargado en Contabilium, se corta
    ANTES de crear la NC (evita huérfana). Se mockea la búsqueda (sin red)."""
    plan = rendicion_ejecutor.PlanEjecucion(
        id_factura=1, numero_factura="A-1", neto_factura=100.0,
        total_con_iva=122.0, saldo_actual=122.0, aplica_nc=True,
        nc_neto=10.0, nc_con_iva=12.2, cobro_efectivo=0.0,
        cobro_cheque=109.8, nro_cheque="12345", body_nc={"x": 1},
        body_cobro={"Id": 1}, id_cliente=5,
    )
    orig = rendicion_web.buscar_idcheque
    rendicion_web.buscar_idcheque = lambda *a, **k: None  # cheque no precargado
    try:
        _, res = rendicion_ejecutor.ejecutar(None, plan, dry_run=False, cookie="c=1")
    finally:
        rendicion_web.buscar_idcheque = orig
    assert res.ok is False
    assert res.id_nc is None, "no debe crear NC si el cheque no está precargado"
    assert "precargado" in (res.error or "").lower(), res.error


def test_login_sin_credenciales():
    """login('', '') levanta LoginError sin tocar la red."""
    try:
        rendicion_web.login("", "")
        ok = False
    except rendicion_web.LoginError:
        ok = True
    assert ok, "login('','') debe levantar LoginError sin red"


def test_planificar_nc_en_detalle_no_en_pagos():
    """La NC va como línea NEGATIVA del Detalle, NO como forma de pago; el neto
    del Detalle == la plata cobrada (fix 2026-07-08)."""
    factura = {
        "Id": 111, "Numero": "A-1", "ImporteTotalBruto": "10.000,00",
        "ImporteTotalNeto": "12.200,00", "Saldo": "12.200,00", "TipoFc": "FAC",
        "IdCliente": 5, "PuntoVenta": 2, "IDMoneda": 2, "TipoDeCambio": 1,
    }
    plan = rendicion_ejecutor.planificar(
        factura, aplica_nc=True, cobro_efectivo=10980.0, cobro_cheque=0.0,
        nro_cheque="", fecha_emision_iso="2026-07-08T00:00:00")
    body = plan.body_cobro
    assert "Detalle" in body, "el caso con NC debe mandar Detalle explícito"
    formas = [p["FormaDePago"] for p in body["Pagos"]]
    assert "NotaCredito" not in formas, ("la NC no va como forma de pago", formas)
    importes = [d["Importe"] for d in body["Detalle"]]
    assert 12200.0 in importes, ("falta la factura positiva", importes)
    assert -1220.0 in importes, ("falta la NC negativa", importes)
    assert abs(sum(importes) - 10980.0) < 0.01, ("neto Detalle != plata", sum(importes))
    # el id de la NC va como placeholder hasta la ejecución
    assert any(d.get("IDComprobante") == "<ID_NC_A_CREAR>" for d in body["Detalle"])


def test_extraer_id_casing_contabilium():
    """anularComprobante devuelve `idComprobante` (minúscula) — 1er test real 2026-07-08."""
    assert rendicion_ejecutor._extraer_id({"idComprobante": 2496173, "errores": ""}) == 2496173
    assert rendicion_ejecutor._extraer_id({"Id": 5}) == 5
    assert rendicion_ejecutor._extraer_id({"ID": 7}) == 7
    assert rendicion_ejecutor._extraer_id({"IdComprobante": 9}) == 9
    assert rendicion_ejecutor._extraer_id({"errores": "x"}) is None
    assert rendicion_ejecutor._extraer_id(None) is None


def test_valor_errores():
    """errores vacío no dispara; errores con texto sí se detecta."""
    assert not rendicion_ejecutor._valor({"errores": ""}, "errores", "Errores")
    assert rendicion_ejecutor._valor({"errores": "falló"}, "errores", "Errores") == "falló"
    assert rendicion_ejecutor._valor({"Errores": "x"}, "errores", "Errores") == "x"


class _Resp:
    """Respuesta HTTP falsa, para probar cómo clasifica `login` los errores."""

    def __init__(self, status, text, ctype="application/json"):
        self.status_code = status
        self.text = text
        self.headers = {"Content-Type": ctype}

    def json(self):
        import json
        return json.loads(self.text)


def test_login_cuerpo_vacio_no_es_contrasena_mala():
    """2026-12-04 (Valeria): Contabilium contesta 200 `[]` con credenciales
    BUENAS y deja la sesión en cookies. `[]` no es un jwt ni un error."""
    assert rendicion_web._jwt_del_cuerpo(_Resp(200, "[]")) is None
    assert rendicion_web._jwt_del_cuerpo(_Resp(200, '{"jwt": "abc"}')) == "abc"
    assert rendicion_web._jwt_del_cuerpo(_Resp(200, "no json", "text/plain")) is None


def test_cookie_de_sesion_toma_todo_el_jar():
    """La sesión nueva viaja en cookies con nombres que no controlamos: van todas."""
    import requests
    jar = requests.cookies.RequestsCookieJar()
    jar.set("CBL-Profile", "perfil", domain=".contabilium.com.uy")
    jar.set("Secure-1CBL", "tok", domain=".contabilium.com.uy")
    jar.set("ASP.NET_SessionId", "sid", domain="app.contabilium.com.uy")
    c = rendicion_web._cookie_de_sesion(None, jar)
    assert "CBL-Profile=perfil" in c and "Secure-1CBL=tok" in c and "ASP.NET_SessionId=sid" in c
    # Formato viejo: el jwt del cuerpo manda y no se duplica.
    c2 = rendicion_web._cookie_de_sesion("viejo", jar)
    assert c2.startswith("Secure-1CBL=viejo") and c2.count("Secure-1CBL=") == 1


def test_login_clasifica_bloqueo_de_cloudflare():
    """403 + HTML = bloqueo de red, NO 'revisá la contraseña' (2026-10-09, Valeria)."""
    r = _Resp(403, "<html><body>Sorry, you have been blocked</body></html>", "text/html")
    assert rendicion_web._parece_bloqueo(r)
    assert "blocked" in rendicion_web._mensaje_del_server(r)


def test_login_mensaje_del_server_json():
    """Un 4xx con JSON muestra lo que dijo Contabilium, no un texto inventado."""
    r = _Resp(400, '{"message": "Credenciales invalidas"}')
    assert not rendicion_web._parece_bloqueo(r)
    assert rendicion_web._mensaje_del_server(r) == "Credenciales invalidas"


def test_login_400_con_html_es_bloqueo():
    """Un 400 que contesta HTML no es la API: es el filtro de adelante."""
    r = _Resp(400, "<!DOCTYPE html><html>nope</html>", "text/html; charset=UTF-8")
    assert rendicion_web._parece_bloqueo(r)


def test_diagnostico_sin_credenciales_no_toca_red():
    """Sin usuario/contraseña ni intenta: no se golpea el login al pedo."""
    try:
        rendicion_web.diagnosticar_login("", "")
    except rendicion_web.LoginError:
        pass
    else:
        raise AssertionError("tendría que haber cortado sin credenciales")


def test_login_usa_el_host_de_uruguay():
    """Contabilium separó el login por país (2026-10): el host genérico
    `.com` es el de Argentina y para country=uy devuelve CONNECTION_EXCEPTION."""
    assert rendicion_web.INTERNALAPI == "https://internalapi.contabilium.com.uy"
    assert rendicion_web.INTERNALAPI_POR_PAIS["uy"] == rendicion_web.INTERNALAPI
    assert rendicion_web.INTERNALAPI_POR_PAIS["ar"] == "https://internalapi.contabilium.com"


def test_diagnostico_primera_variante_es_la_actual():
    """La línea de base tiene que ser EXACTAMENTE lo que hace login() hoy:
    si no, no se puede saber si una variante mejora algo."""
    nombre, url, country, extra = rendicion_web.VARIANTES_LOGIN[0]
    assert url == f"{rendicion_web.INTERNALAPI}/api/login", url
    assert country == "uy"
    assert extra == {}, "la baseline no lleva headers extra"
    assert len(rendicion_web.VARIANTES_LOGIN) <= 5, "no golpear de más el login"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    fallos = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            fallos += 1
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{len(tests) - fallos}/{len(tests)} tests OK")
    sys.exit(1 if fallos else 0)
