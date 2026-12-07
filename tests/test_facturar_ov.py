"""facturarOV (decisión 2026-12-07, opción C): se usa siempre que lo elegido
coincide con lo que facturarOV hace solo; si no, el camino de siempre.

Sin red: se reemplazan los helpers HTTP del módulo.
"""
from datetime import date, timedelta

import pytest
import requests

import facturador

BASE = dict(
    condicion_venta_nombre="30 Cuenta Corriente",
    punto_venta_id=874,
    inventario_id=832,
)


def _orden(**kw):
    o = {
        "ID": 2702765,
        "NumeroOrden": "00013892",
        "Estado": "Pendiente",
        "IDComprobante": 0,
        "Comprador": "ELECTRONICA ROGGIA",
        "IDCliente": 1,
        "Observaciones": facturador.MACHETE_CUENTAS,
        "Items": [{"IdConcepto": 67993, "Cantidad": 10.0, "Concepto": "EX A 105",
                   "PrecioUnitario": 248.85, "Iva": 22.0, "Bonificacion": 0.0,
                   "IDMoneda": 794}],
    }
    o.update(kw)
    return o


# ---------------------------------------------------------------- la regla

def test_orden_comun_va_por_facturar_ov():
    assert facturador.motivo_para_no_usar_facturar_ov(
        _orden(), vendedor_email="NESTOR@SUPRABOND.COM.UY", **BASE) is None


@pytest.mark.parametrize("cambio, esperado", [
    (dict(adenda="Sucursal 3 - OC 123"), "adenda"),
    (dict(orden=_orden(Comprador="SODIMAC URUGUAY")), "SODIMAC"),
    (dict(tipo_fc="NCF"), "NCF"),
    (dict(fecha_emision=date.today() - timedelta(days=1)), "fecha"),
    (dict(orden=_orden(Estado="Cancelada")), "Cancelada"),
    (dict(orden=_orden(NumeroOrden="")), "número"),
    (dict(condicion_venta_nombre="60 Cuenta Corriente"), "condición"),
    (dict(punto_venta_id=999), "punto de venta"),
    (dict(inventario_id=1), "depósito"),
    (dict(vendedor_email="OPJESICA@SUPRABOND.COM.UY"), "reemplaza"),
])
def test_lo_que_facturar_ov_no_sabe_hacer_va_por_el_camino_viejo(cambio, esperado):
    args = dict(BASE)
    orden = cambio.pop("orden", _orden())
    args.update(cambio)
    motivo = facturador.motivo_para_no_usar_facturar_ov(orden, **args)
    assert motivo and esperado in motivo, motivo


def test_fecha_de_hoy_no_cuenta_como_cambio():
    assert facturador.motivo_para_no_usar_facturar_ov(
        _orden(), fecha_emision=date.today(), **BASE) is None


# ---------------------------------------------------------- la llamada

class _R:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


OK = {"ID": 3046233, "CAE": "90254781336", "Numero": "FAC A-00037102",
      "Error": None, "FiscalUrl": "u", "LinkPublico": "l", "FechaCAE": "x"}


def _instalar(monkeypatch, respuestas, orden_releida=None):
    """`_get` devuelve/levanta lo de `respuestas` en orden y registra paths."""
    llamadas = []
    cola = list(respuestas)

    def fake_get(session, path):
        llamadas.append(path)
        r = cola.pop(0)
        if isinstance(r, Exception):
            raise r
        return session, r

    monkeypatch.setattr(facturador, "_get", fake_get)
    monkeypatch.setattr(facturador, "obtener_orden",
                        lambda s, i: (s, orden_releida or _orden()))
    return llamadas


def test_usa_get_con_el_numero_visible(monkeypatch):
    llamadas = _instalar(monkeypatch, [_R(200, OK)],
                         orden_releida=_orden(Estado="Finalizada", IDComprobante=3046233))
    _, em = facturador.facturar_por_ov(object(), _orden())
    assert llamadas == ["/api/comprobantes/facturarOV?nro=13892"]
    assert em["Numero"] == "FAC A-00037102" and em["CAE"]


def test_error_de_contabilium_sin_factura_levanta_y_no_reintenta(monkeypatch):
    llamadas = _instalar(monkeypatch, [_R(200, {"Error": "sin stock", "ID": 0})])
    with pytest.raises(facturador.FacturadorError, match="no emitió"):
        facturador.facturar_por_ov(object(), _orden())
    assert sum("facturarOV" in p for p in llamadas) == 1


def test_sin_respuesta_pero_la_orden_quedo_facturada_devuelve_esa(monkeypatch):
    """Timeout: puede haber emitido. Se pregunta a la orden, nunca se reintenta."""
    llamadas = _instalar(
        monkeypatch,
        [requests.Timeout("lento"), _R(200, {"Numero": "FAC A-1", "Cae": "9"})],
        orden_releida=_orden(Estado="Finalizada", IDComprobante=555),
    )
    _, em = facturador.facturar_por_ov(object(), _orden())
    assert em["ID"] == 555 and em["Numero"] == "FAC A-1"
    assert sum("facturarOV" in p for p in llamadas) == 1


def test_sin_respuesta_y_sin_factura_levanta(monkeypatch):
    llamadas = _instalar(monkeypatch, [requests.ConnectionError("corte")])
    with pytest.raises(facturador.FacturadorError, match="no emitió"):
        facturador.facturar_por_ov(object(), _orden())
    assert sum("facturarOV" in p for p in llamadas) == 1


# ------------------------------------------------- facturar_orden elige

def _pipeline(monkeypatch, orden):
    usado = []
    monkeypatch.setattr(facturador, "obtener_orden", lambda s, i: (s, orden))
    monkeypatch.setattr(facturador, "facturar_por_ov",
                        lambda s, o: (usado.append("ov") or s, OK))
    monkeypatch.setattr(facturador, "crear_borrador",
                        lambda s, b: (usado.append("crear") or s, 77))
    monkeypatch.setattr(facturador, "emitir_fe",
                        lambda s, i: (s, {"CAE": "1", "Numero": "FAC A-2"}))
    monkeypatch.setattr(facturador, "cancelar_orden",
                        lambda s, i: usado.append("cancelar") or s)
    return usado


def test_facturar_orden_comun_no_cancela(monkeypatch):
    usado = _pipeline(monkeypatch, _orden())
    _, r = facturador.facturar_orden(object(), 2702765, vendedor_email="NESTOR@SUPRABOND.COM.UY", **BASE)
    assert usado == ["ov"]
    assert r["via"] == "facturarOV" and r["numero"] == "FAC A-00037102"
    assert r["orden_cancelada"] is False


def test_facturar_orden_con_adenda_usa_el_camino_viejo_y_cancela(monkeypatch):
    usado = _pipeline(monkeypatch, _orden())
    _, r = facturador.facturar_orden(object(), 2702765, adenda="Suc 3", **BASE)
    assert usado == ["crear", "cancelar"]
    assert r["via"] == "crear" and "adenda" in r["motivo_camino_viejo"]


def test_iva_raro_frena_antes_de_facturar_ov(monkeypatch):
    """El body se arma igual: un IVA no revisado frena antes de emitir."""
    orden = _orden()
    orden["Items"][0]["Iva"] = 7.0
    usado = _pipeline(monkeypatch, orden)
    with pytest.raises(Exception):
        facturador.facturar_orden(object(), 2702765, **BASE)
    assert usado == []


def test_factura_enlazada_a_otra_orden_levanta(monkeypatch):
    """`nro` es el número visible: si la factura no quedó en ESTA orden, alarma."""
    _instalar(monkeypatch, [_R(200, OK)],
              orden_releida=_orden(IDComprobante=0))
    with pytest.raises(facturador.FacturadorError, match="No la vuelvas a emitir"):
        facturador.facturar_por_ov(object(), _orden())


def test_enlazada_sin_cae_no_es_emitida(monkeypatch):
    """Timeout + la orden apunta a un borrador sin CAE: estado desconocido."""
    _instalar(
        monkeypatch,
        [requests.Timeout("lento"), _R(200, {"Numero": "FAC A-00000000", "Cae": None})],
        orden_releida=_orden(IDComprobante=555),
    )
    with pytest.raises(facturador.FacturadorError, match="desconocido"):
        facturador.facturar_por_ov(object(), _orden())


def test_observaciones_que_la_app_corrige_van_por_el_camino_viejo(monkeypatch):
    """Sin el machete de cuentas (o con un sello interno), facturarOV las
    copiaría mal: manda la corrección de la app."""
    usado = _pipeline(monkeypatch, _orden(Observaciones="Entregar de mañana"))
    _, r = facturador.facturar_orden(object(), 2702765, **BASE)
    assert usado == ["crear", "cancelar"]
    assert "observaciones" in r["motivo_camino_viejo"]
