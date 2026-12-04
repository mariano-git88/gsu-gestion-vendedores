"""
Tests del buzón de armados (Picking del depósito → facturador).

El buzón es un log append-only en Google Sheets: la app de Picking apenda
un evento `armado` y el facturador apenda `facturado`. El estado de una
orden es su ÚLTIMO evento.

Se hizo append-only a propósito: reintentar una escritura en Sheets duplica
filas (ver `feedback_gsheets_reintento_solo_lecturas`), y la PC del depósito
va a reintentar cada vez que se le corte internet. Con eventos, un duplicado
es inofensivo — pero solo si la derivación del estado lo descarta bien. Eso
es lo que verifican estos tests.

Son puros: no tocan red ni Sheets.
"""

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import facturador  # noqa: E402
import gsheets  # noqa: E402


def _evento(**kw):
    """Fila del buzón con todas las columnas, para no repetirlas en cada test."""
    fila = {c: "" for c in gsheets.ARMADOS_COLUMNS}
    fila.update(kw)
    return fila


def _df(*eventos):
    return pd.DataFrame(list(eventos), columns=gsheets.ARMADOS_COLUMNS)


# ---------------------------------------------------------------------
# Derivación del estado
# ---------------------------------------------------------------------

def test_una_orden_armada_queda_pendiente():
    df = _df(_evento(
        timestamp="2026-08-07T18:00:00Z", evento="armado",
        id_orden="2311651", numero_orden="00012036", bultos="3",
    ))
    pend = facturador.armados_pendientes_de_facturar(df)
    assert len(pend) == 1
    assert pend.iloc[0]["numero_orden"] == "00012036"
    assert pend.iloc[0]["bultos"] == "3"


def test_orden_facturada_no_aparece_como_pendiente():
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden="2311651"),
        _evento(timestamp="2026-08-07T19:30:00Z", evento="facturado",
                id_orden="2311651", id_comprobante="2589858", cae="123456"),
    )
    assert facturador.armados_pendientes_de_facturar(df).empty
    estado = facturador.derivar_estado_armados(df)
    assert estado.iloc[0]["estado"] == "facturado"
    assert estado.iloc[0]["id_comprobante"] == "2589858"


def test_armado_reenviado_no_duplica_la_orden():
    """La PC del depósito reintenta el envío si se le cortó internet, así que
    el mismo armado puede quedar apendado dos o tres veces. Tiene que
    aparecer UNA sola vez en la cola."""
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                id_orden="2311651", bultos="3"),
        _evento(timestamp="2026-08-07T18:05:00Z", evento="armado",
                id_orden="2311651", bultos="3"),
        _evento(timestamp="2026-08-07T18:11:00Z", evento="armado",
                id_orden="2311651", bultos="3"),
    )
    pend = facturador.armados_pendientes_de_facturar(df)
    assert len(pend) == 1


def test_un_reenvio_tardio_no_resucita_una_orden_ya_facturada():
    """Caso feo: el depósito reintenta un armado que ya se facturó. Como el
    reintento llega DESPUÉS, sería el último evento y la orden volvería a la
    cola de Valeria — con riesgo de facturarla dos veces.

    Se resuelve mirando si la orden tiene algún evento `facturado`, no solo
    el último."""
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden="2311651"),
        _evento(timestamp="2026-08-07T19:30:00Z", evento="facturado",
                id_orden="2311651", id_comprobante="2589858"),
        _evento(timestamp="2026-08-07T20:00:00Z", evento="armado", id_orden="2311651"),
    )
    assert facturador.armados_pendientes_de_facturar(df).empty


def test_un_armado_posterior_a_la_factura_queda_marcado():
    """No alcanza con dejarla fuera de la cola: puede ser un rearmado de
    verdad y alguien tiene que poder verlo."""
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-08-07T19:30:00Z", evento="facturado", id_orden="1"),
        _evento(timestamp="2026-08-07T20:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden="2"),
        _evento(timestamp="2026-08-07T19:30:00Z", evento="facturado", id_orden="2"),
    )
    estado = facturador.derivar_estado_armados(df).set_index("id_orden")
    assert bool(estado.loc["1", "rearmado_post_factura"]) is True
    assert bool(estado.loc["2", "rearmado_post_factura"]) is False


def test_una_orden_anulada_sale_de_la_cola():
    """NP 12773: el cliente canceló un pedido ya armado. Contabilium no
    distingue esa cancelación de la que se hace para liberar stock, así que
    la salida es un evento explícito."""
    df = _df(
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-09-30T13:00:00Z", evento="anulado", id_orden="1"),
    )
    assert facturador.armados_pendientes_de_facturar(df).empty
    assert facturador.derivar_estado_armados(df).iloc[0]["estado"] == "anulado"


def test_un_rearmado_despues_de_anular_vuelve_a_la_cola():
    """El vendedor agregó ítems: se anula, se relee la orden y se arma de
    nuevo. Tiene que volver a la cola con el armado nuevo."""
    df = _df(
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado",
                id_orden="1", bultos="2"),
        _evento(timestamp="2026-09-30T13:00:00Z", evento="anulado", id_orden="1"),
        _evento(timestamp="2026-09-30T14:00:00Z", evento="armado",
                id_orden="1", bultos="3"),
    )
    pend = facturador.armados_pendientes_de_facturar(df)
    assert len(pend) == 1
    assert pend.iloc[0]["bultos"] == "3"


def test_un_reenvio_tardio_no_resucita_una_orden_anulada():
    """El depósito reintenta un armado viejo DESPUÉS de anularlo: la fila
    llega más tarde a la planilla, pero lleva el timestamp del armado
    original, así que la anulación sigue ganando."""
    df = _df(
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-09-30T13:00:00Z", evento="anulado", id_orden="1"),
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado", id_orden="1"),
    )
    assert facturador.armados_pendientes_de_facturar(df).empty


def test_la_anulacion_del_facturador_gana_aunque_cambie_el_formato_de_fecha():
    """Una fecha sin fracción ("...:00Z") y otra con ella ("...654321-03:00",
    como las escribe el facturador): pandas infería
    el formato de la primera fila y dejaba la otra en NaT sin avisar: la
    anulación quedaba como el evento más viejo y la orden volvía a la cola."""
    df = _df(
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-09-30T10:30:00.654321-03:00", evento="anulado",
                id_orden="1"),
    )
    assert facturador.armados_pendientes_de_facturar(df).empty


def test_anular_despues_de_facturar_no_es_un_rearmado():
    df = _df(
        _evento(timestamp="2026-09-30T12:00:00Z", evento="armado", id_orden="1"),
        _evento(timestamp="2026-09-30T13:00:00Z", evento="facturado", id_orden="1"),
        _evento(timestamp="2026-09-30T14:00:00Z", evento="anulado", id_orden="1"),
    )
    estado = facturador.derivar_estado_armados(df)
    assert estado.iloc[0]["estado"] == "facturado"
    assert bool(estado.iloc[0]["rearmado_post_factura"]) is False


def test_los_kilos_llegan_a_la_cola():
    df = _df(_evento(
        timestamp="2026-10-29T12:00:00Z", evento="armado", id_orden="1",
        bultos="2", kilos="12.5", kilos_bultos="4.5;8",
    ))
    pend = facturador.armados_pendientes_de_facturar(df)
    assert pend.iloc[0]["kilos"] == "12.5"
    assert pend.iloc[0]["kilos_bultos"] == "4.5;8"


def test_ordenes_distintas_no_se_pisan():
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                id_orden="2311651", numero_orden="00012036"),
        _evento(timestamp="2026-08-07T18:10:00Z", evento="armado",
                id_orden="2311652", numero_orden="00012037"),
        _evento(timestamp="2026-08-07T19:00:00Z", evento="facturado",
                id_orden="2311651"),
    )
    pend = facturador.armados_pendientes_de_facturar(df)
    assert list(pend["numero_orden"]) == ["00012037"]


def test_las_mas_viejas_primero():
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                id_orden="3", numero_orden="00000003"),
        _evento(timestamp="2026-08-05T09:00:00Z", evento="armado",
                id_orden="1", numero_orden="00000001"),
        _evento(timestamp="2026-08-06T14:00:00Z", evento="armado",
                id_orden="2", numero_orden="00000002"),
    )
    pend = facturador.armados_pendientes_de_facturar(df)
    assert list(pend["numero_orden"]) == ["00000001", "00000002", "00000003"]


# ---------------------------------------------------------------------
# El detalle de items
# ---------------------------------------------------------------------

def test_items_se_deserializan():
    items = [
        {"codigo": "MTJ 400", "concepto": "ADHESIVO", "pedido": 6, "escaneado": 6, "combo": False},
        {"codigo": "CDB H 30 D", "concepto": "CANDADO", "pedido": 4, "escaneado": 3, "combo": False},
    ]
    df = _df(_evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                     id_orden="2311651", items_json=json.dumps(items)))
    pend = facturador.armados_pendientes_de_facturar(df)
    assert pend.iloc[0]["items"][1]["escaneado"] == 3


def test_items_rotos_no_tumban_la_pantalla():
    """Si la celda se truncó (el límite de Sheets son 50.000 caracteres), la
    orden tiene que seguir apareciendo, sin detalle."""
    df = _df(_evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                     id_orden="2311651", numero_orden="00012036",
                     items_json='[{"codigo": "MTJ 400", "pedi'))
    pend = facturador.armados_pendientes_de_facturar(df)
    assert len(pend) == 1
    assert pend.iloc[0]["items"] == []


def test_sin_items_no_rompe():
    df = _df(_evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden="1"))
    assert facturador.armados_pendientes_de_facturar(df).iloc[0]["items"] == []


# ---------------------------------------------------------------------
# Bordes
# ---------------------------------------------------------------------

def test_buzon_vacio():
    df = pd.DataFrame({c: pd.Series(dtype="object") for c in gsheets.ARMADOS_COLUMNS})
    assert facturador.armados_pendientes_de_facturar(df).empty


def test_filas_sin_id_orden_se_descartan():
    df = _df(
        _evento(timestamp="2026-08-07T18:00:00Z", evento="armado", id_orden=""),
        _evento(timestamp="2026-08-07T18:01:00Z", evento="armado", id_orden="2311651"),
    )
    assert len(facturador.armados_pendientes_de_facturar(df)) == 1


def test_el_numero_de_orden_conserva_los_ceros():
    """Si en algún momento el buzón se escribe con USER_ENTERED en vez de RAW,
    Sheets convierte "00012036" en 12036 y el cruce contra Contabilium se
    rompe en silencio. Este test fija la expectativa del lado de la lectura."""
    df = _df(_evento(timestamp="2026-08-07T18:00:00Z", evento="armado",
                     id_orden="2311651", numero_orden="00012036"))
    pend = facturador.armados_pendientes_de_facturar(df)
    assert pend.iloc[0]["numero_orden"].startswith("000")


# ---------------------------------------------------------------------
# La adenda en las observaciones de la factura
# ---------------------------------------------------------------------

# Las Observaciones de las órdenes de GSU arrancan con este machete.
#
# Apunta a la constante real y no a una copia: la copia que había acá decía
# "ITAU" sin tilde, así que no era el mismo texto y los tests podían pasar con
# un machete que en producción no existe.
_MACHETE = facturador.MACHETE_CUENTAS


def test_sin_adenda_las_observaciones_quedan_igual():
    assert facturador._observaciones_con_adenda(_MACHETE, None) == _MACHETE
    assert facturador._observaciones_con_adenda(_MACHETE, "  ") == _MACHETE


def test_la_adenda_va_primero():
    """Va adelante para que sea lo primero que se lee en la factura, y para
    que si hay que recortar se pierda el machete y no el dato."""
    out = facturador._observaciones_con_adenda(_MACHETE, "SODIMAC Sucursal Carrasco")
    assert out.startswith("SODIMAC Sucursal Carrasco")
    assert "BROU" in out


def test_una_adenda_larga_no_se_recorta():
    """El caso que importa: si la suma pasa el tope, lo que se corta es el
    machete de cuentas bancarias, nunca la sucursal ni la orden de compra."""
    adenda = "OC 4500123456 - SODIMAC Sucursal Nuevocentro - " + ("detalle " * 40)
    out = facturador._observaciones_con_adenda(_MACHETE, adenda)
    assert len(out) <= facturador.OBSERVACIONES_MAX
    assert out.startswith(adenda.strip()[:60])
    assert adenda.strip() in out


def test_orden_sin_observaciones():
    """Este test afirmaba que sin Observaciones quedaba SOLO la adenda — o sea
    que daba por buena la factura sin el machete de cuentas bancarias. Es
    justo lo que reportó Valeria el 2/9/2026."""
    out = facturador._observaciones_con_adenda("", "OC 12345")
    assert out.startswith("OC 12345")
    assert facturador.MACHETE_CUENTAS in out


def test_adenda_mas_larga_que_el_tope_se_corta_al_tope():
    out = facturador._observaciones_con_adenda(_MACHETE, "X" * 700)
    assert len(out) == facturador.OBSERVACIONES_MAX


def test_el_body_de_la_factura_lleva_la_adenda():
    orden = {
        "ID": 2311651,
        "IDCliente": 415839,
        "Observaciones": _MACHETE,
        "Items": [{
            "IdConcepto": 123, "Cantidad": 2, "Concepto": "ADHESIVO",
            "PrecioUnitario": "1.234,56", "Iva": 22, "Bonificacion": 0,
            "IDMoneda": 794,
        }],
    }
    body = facturador.mapear_orden_a_body_crear(
        orden, condicion_venta_nombre="30 Cuenta Corriente",
        punto_venta_id=1, inventario_id=1,
        adenda="OC 88-2026 SODIMAC Carrasco",
    )
    assert body["Observaciones"].startswith("OC 88-2026 SODIMAC Carrasco")
    assert body["RefExterna"] == "2311651"


# ---------------------------------------------------------------------
# El IVA no se adivina
#
# Valeria Falero (2026-08-31) contó que uno de los errores que caza a ojo
# antes de facturar son "productos sin el IVA". El código hacía justo lo
# contrario de ayudarla: `float(it.get("Iva") or 22)` emitía con 22 igual,
# en silencio. Si la facturación se mueve al depósito ese ojo no está.
# ---------------------------------------------------------------------

def _orden_con_iva(iva):
    return {
        "ID": 2311651,
        "IDCliente": 415839,
        "Observaciones": _MACHETE,
        "Items": [{
            "IdConcepto": 123, "Cantidad": 2, "Concepto": "ADHESIVO SB-100",
            "PrecioUnitario": "1.234,56", "Iva": iva, "Bonificacion": 0,
            "IDMoneda": 794,
        }],
    }


def _mapear(orden):
    return facturador.mapear_orden_a_body_crear(
        orden, condicion_venta_nombre="30 Cuenta Corriente",
        punto_venta_id=1, inventario_id=1,
    )


def test_iva_22_pasa():
    assert _mapear(_orden_con_iva(22))["Items"][0]["Iva"] == 22.0


def test_iva_10_pasa():
    assert _mapear(_orden_con_iva(10))["Items"][0]["Iva"] == 10.0


def test_producto_sin_iva_frena_la_factura():
    """El caso de Valeria: antes salía con 22 y nadie se enteraba."""
    for vacio in (None, "", "   "):
        with pytest.raises(facturador.IvaNoConfiableError) as e:
            _mapear(_orden_con_iva(vacio))
        assert "ADHESIVO SB-100" in str(e.value)
        assert "no se puede" in str(e.value).lower()


def test_iva_cero_frena_en_vez_de_convertirse_en_22():
    """`0 or 22` da 22: un exento se facturaba con IVA. Ahora frena."""
    with pytest.raises(facturador.IvaNoConfiableError) as e:
        _mapear(_orden_con_iva(0))
    assert "0%" in str(e.value)


def test_iva_con_tasa_rara_frena():
    with pytest.raises(facturador.IvaNoConfiableError):
        _mapear(_orden_con_iva(21))


def test_iva_ilegible_frena():
    with pytest.raises(facturador.IvaNoConfiableError):
        _mapear(_orden_con_iva("veintidós"))


def test_el_error_de_iva_es_un_no_facturable():
    """El facturador ya atrapa OrdenNoFacturableError para saltear la orden
    y seguir con el lote; el error de IVA tiene que entrar por ahí."""
    assert issubclass(
        facturador.IvaNoConfiableError, facturador.OrdenNoFacturableError
    )


def test_revisar_iva_lista_los_problemas_sin_romper():
    """La cola del depósito los muestra como bloqueo ANTES de apretar Emitir."""
    orden = _orden_con_iva(22)
    orden["Items"].append({
        "IdConcepto": 456, "Cantidad": 1, "Concepto": "SELLADOR SB-200",
        "PrecioUnitario": "500,00", "Iva": None, "Bonificacion": 0,
    })
    problemas = facturador.revisar_iva_de_la_orden(orden)
    assert len(problemas) == 1
    assert "SELLADOR SB-200" in problemas[0]


def test_revisar_iva_no_dice_nada_si_esta_todo_bien():
    assert facturador.revisar_iva_de_la_orden(_orden_con_iva(22)) == []


# ---------------------------------------------------------------------
# Clientes que no se pueden facturar sin adenda
#
# Contabilium no tiene sucursales: la sucursal y el número de orden de
# compra del cliente se escriben a mano en la adenda. Ese dato no está en
# ningún sistema (la orden lleva un texto fijo en Observaciones), así que
# el depósito no lo tiene. Valeria, 2026-08-31.
# ---------------------------------------------------------------------

def test_grandes_superficies_exigen_adenda():
    for nombre in (
        "TIENDA INGLESA S.A.",
        "Sodimac Uruguay S.A.",
        "MOSCA HNOS SA",
        "KROSER S.A.",
    ):
        assert facturador.cliente_exige_adenda(nombre), nombre


def test_un_cliente_cualquiera_no_exige_adenda():
    assert facturador.cliente_exige_adenda("FERRETERIA LOS ANDES SRL") is None
    assert facturador.cliente_exige_adenda("") is None
    assert facturador.cliente_exige_adenda(None) is None


def test_devuelve_cual_matcheo_para_poder_nombrarlo():
    assert facturador.cliente_exige_adenda("Sodimac Uruguay S.A.") == "SODIMAC"


def test_fin_de_mes():
    from datetime import date as _date
    assert facturador.es_fin_de_mes(_date(2026, 8, 31))
    assert not facturador.es_fin_de_mes(_date(2026, 8, 15))
    # Febrero no bisiesto: el 28 es el último día.
    assert facturador.es_fin_de_mes(_date(2026, 2, 28))
    assert not facturador.es_fin_de_mes(_date(2026, 2, 20))
    # Y uno de 30 días.
    assert facturador.es_fin_de_mes(_date(2026, 9, 30))
    assert not facturador.es_fin_de_mes(_date(2026, 9, 28))


# ---------------------------------------------------------------------
# Diagnóstico de stock
#
# Contabilium rechaza con "El producto no tiene stock suficiente en el
# inventario seleccionado" sin decir cuál. Y valida contra el stock LIBRE,
# que la propia orden reserva: visto el 1/9/2026 en la orden 00012321 de
# Sodimac, ABROJO SUJETADOR pedía 3, había 3, reservados 3, libre 0.
# ---------------------------------------------------------------------

class _RespFalsa:
    def __init__(self, payload): self.status_code, self._p = 200, payload
    def json(self): return self._p


def _stock(actual, reservado, mflex=0.0):
    return {
        "stock": [
            {"Codigo": "VENTAS", "StockActual": actual, "StockReservado": reservado,
             "StockConReservas": actual - reservado},
            {"Codigo": "MFLEX", "StockActual": mflex, "StockReservado": 0.0,
             "StockConReservas": mflex},
        ]
    }


def _diagnosticar(monkeypatch, orden, respuestas):
    llamadas = iter(respuestas)
    monkeypatch.setattr(facturador, "_get", lambda s, path: (s, _RespFalsa(next(llamadas))))
    _, problemas = facturador.diagnosticar_stock(None, orden)
    return problemas


def _orden_items(*pares):
    return {"ID": 1, "Items": [
        {"Codigo": c, "Concepto": c, "Cantidad": n} for c, n in pares
    ]}


def test_no_reporta_nada_si_hay_stock_libre(monkeypatch):
    assert _diagnosticar(monkeypatch, _orden_items(("A", 3)), [_stock(100, 10)]) == []


def test_encuentra_el_item_sin_stock_libre(monkeypatch):
    p = _diagnosticar(monkeypatch, _orden_items(("ABROJO", 3)), [_stock(3, 3)])
    assert len(p) == 1
    assert p[0]["concepto"] == "ABROJO"
    assert p[0]["stock"] == 3 and p[0]["reservado"] == 3 and p[0]["libre"] == 0


def test_señala_solo_el_problematico_entre_varios(monkeypatch):
    p = _diagnosticar(
        monkeypatch,
        _orden_items(("BIEN", 12), ("ABROJO", 3), ("TAMBIEN BIEN", 24)),
        [_stock(2041, 12), _stock(3, 3), _stock(541, 24)],
    )
    assert [x["concepto"] for x in p] == ["ABROJO"]


def test_avisa_donde_mas_hay_stock(monkeypatch):
    p = _diagnosticar(monkeypatch, _orden_items(("X", 10)), [_stock(0, 0, mflex=50)])
    assert p[0]["otros_depositos"] == {"MFLEX": 50.0}


def test_item_sin_codigo_no_rompe(monkeypatch):
    orden = {"ID": 1, "Items": [{"Codigo": "", "Concepto": "libre", "Cantidad": 1}]}
    monkeypatch.setattr(facturador, "_get", lambda s, p: (_ for _ in ()).throw(AssertionError("no debería consultar")))
    _, problemas = facturador.diagnosticar_stock(None, orden)
    assert problemas == []


# ---------------------------------------------------------------------
# "Cancelada" no significa "ya facturada"
#
# Una orden queda Cancelada por dos motivos OPUESTOS: porque se emitió la
# factura (cancelar libera la reserva, lo hace facturar_orden al final) o
# porque alguien la canceló SIN emitir nada, para destrabar el stock que
# ella misma reservaba. Verificado el 2/9/2026 contra producción: la orden
# 2291825 está Cancelada Y facturada (A-00035153); la 2376407 está
# Cancelada y SIN facturar. El estado no distingue; RefExterna sí.
# ---------------------------------------------------------------------

def _comprobantes(*items):
    return lambda session, path: (session, list(items))


def test_encuentra_la_factura_de_la_orden(monkeypatch):
    monkeypatch.setattr(facturador.api_loader, "api_paginate", _comprobantes(
        {"Numero": "A-00035153", "RefExterna": "2291825", "Cae": "123"},
        {"Numero": "A-00035154", "RefExterna": "999", "Cae": "456"},
    ))
    _, comp = facturador.comprobante_de_la_orden(None, 2291825)
    assert comp["Numero"] == "A-00035153"


def test_orden_cancelada_sin_factura_devuelve_none(monkeypatch):
    monkeypatch.setattr(facturador.api_loader, "api_paginate", _comprobantes(
        {"Numero": "A-00035153", "RefExterna": "2291825", "Cae": "123"},
    ))
    _, comp = facturador.comprobante_de_la_orden(None, 2376407)
    assert comp is None


def test_un_borrador_no_cuenta_como_facturada(monkeypatch):
    """Si contara, un borrador colgado bloquearía la factura de verdad."""
    monkeypatch.setattr(facturador.api_loader, "api_paginate", _comprobantes(
        {"Numero": f"FAC A{facturador.SUFIJO_BORRADOR}", "RefExterna": "2376407"},
    ))
    _, comp = facturador.comprobante_de_la_orden(None, 2376407)
    assert comp is None


def test_comprobante_sin_refexterna_no_matchea(monkeypatch):
    """Los emitidos desde la web de Contabilium no traen RefExterna."""
    monkeypatch.setattr(facturador.api_loader, "api_paginate", _comprobantes(
        {"Numero": "A-00035153", "RefExterna": "", "Cae": "123"},
    ))
    _, comp = facturador.comprobante_de_la_orden(None, 2376407)
    assert comp is None


# ---------------------------------------------------------------------
# El machete de cuentas bancarias va en TODA factura
#
# Llegaba a la factura solo porque venía en las Observaciones de la orden,
# que las escribe Carga de Pedidos. Las órdenes creadas a mano en la web de
# Contabilium las tienen vacías —13 de 60 en ago-sep 2026, casi todas de
# Sodimac— y esas facturas salían sin machete. Valeria lo notó el 2/9 al
# escribir una adenda: ahí quedaba la adenda sola y se veía.
# ---------------------------------------------------------------------

def test_orden_sin_observaciones_igual_lleva_el_machete():
    out = facturador._observaciones_con_adenda("", "MALDONADO - OC #499048")
    assert out.startswith("MALDONADO - OC #499048")
    assert facturador.MACHETE_CUENTAS in out


def test_sin_observaciones_y_sin_adenda_lleva_el_machete():
    assert facturador._observaciones_con_adenda("", "") == facturador.MACHETE_CUENTAS


def test_la_adenda_no_reemplaza_las_observaciones_que_ya_estaban():
    """El caso que sí andaba: la orden trae el machete y se agrega la adenda."""
    out = facturador._observaciones_con_adenda(_MACHETE, "ORDEN DE VENTA N° 00012351")
    assert out.startswith("ORDEN DE VENTA N° 00012351")
    assert _MACHETE.strip() in out


def test_el_machete_no_se_desincronizo():
    """La constante está duplicada en pedidos_orden (importarlo acá tarda
    ~40s). Si alguien cambia una cuenta bancaria en un lado y no en el otro,
    las facturas y las órdenes dirían cosas distintas."""
    import re
    fuente = Path(__file__).resolve().parents[1] / "pedidos_orden.py"
    texto = fuente.read_text(encoding="utf-8")
    bloque = re.search(r"OBSERVACIONES_ADENDA = \(\n(.*?)\n\)", texto, re.S)
    assert bloque, "no encontré OBSERVACIONES_ADENDA en pedidos_orden.py"
    literal = "".join(re.findall(r'"([^"]*)"', bloque.group(1)))
    assert literal == facturador.MACHETE_CUENTAS


# ---------------------------------------------------------------------
# Clientes con formato ASU (Grupo Disco)
#
# Su factura electrónica tiene que llevar el número de orden y el GLN de
# entrega en el XML. Esos datos se cargan a mano en el campo "Ref. Externa"
# de la ORDEN DE VENTA, que la API NO expone: verificado el 4/9/2026, el
# detalle de la orden devuelve solo Comprador, Estado, EstadoWMS,
# FechaCreacion, FechaVencimiento, ID, IDCliente, IDComprobante, IDPack,
# Integracion, NumeroOrden, Observaciones, Total, TotalNeto e Items.
# No se puede leer, así que no se puede trasladar.
# ---------------------------------------------------------------------

class _RespCliente:
    def __init__(self, payload, status=200):
        self.status_code, self._p = status, payload
    def json(self): return self._p


def _con_tags(monkeypatch, payload, status=200):
    monkeypatch.setattr(
        facturador, "_get",
        lambda s, path: (s, _RespCliente(payload, status)),
    )


def test_detecta_el_tag_asu(monkeypatch):
    _con_tags(monkeypatch, {"RazonSocial": "SUPERMERCADOS DISCO", "Tags": ["ASU"]})
    _, es = facturador.cliente_tiene_tag(None, 146599)
    assert es is True


def test_cliente_sin_tags_no_es_asu(monkeypatch):
    _con_tags(monkeypatch, {"RazonSocial": "OLSALA SRL", "Tags": None})
    _, es = facturador.cliente_tiene_tag(None, 415839)
    assert es is False


def test_tag_en_minuscula_o_con_espacios_igual_cuenta(monkeypatch):
    _con_tags(monkeypatch, {"Tags": [" asu "]})
    _, es = facturador.cliente_tiene_tag(None, 1)
    assert es is True


def test_tags_como_string_suelto(monkeypatch):
    """Por si la API devuelve un string en vez de una lista."""
    _con_tags(monkeypatch, {"Tags": "ASU"})
    _, es = facturador.cliente_tiene_tag(None, 1)
    assert es is True


def test_otro_tag_no_lo_confunde(monkeypatch):
    _con_tags(monkeypatch, {"Tags": ["MAYORISTA", "ASUNCION"]})
    _, es = facturador.cliente_tiene_tag(None, 1)
    assert es is False


def test_si_no_se_puede_leer_el_cliente_no_bloquea(monkeypatch):
    """Fallar abierto: un 404 no puede frenar la facturación de todos."""
    _con_tags(monkeypatch, {}, status=404)
    _, es = facturador.cliente_tiene_tag(None, 1)
    assert es is False


# ---------------------------------------------------------------------
# Contabilium escribe sellos internos en las Observaciones de la orden
#
# Al cancelar una orden desde la web, Contabilium PISA ese campo con
# "Anulada manualmente por usuario FULANO@...". Como la factura copia las
# Observaciones de la orden, esa leyenda salía impresa en el PDF del
# cliente y se llevaba puesto el machete. Visto el 7/9/2026 en la orden
# 00012322 (SODIMAC): la factura FAC A-00035656 salió con
# "PLAZA ITALIA - OC #499107 | Anulada manualmente por usuario OPVALERIA@…".
#
# Y cancelar la orden es un paso NORMAL del circuito: es cómo se libera el
# stock que la orden se reserva a sí misma.
# ---------------------------------------------------------------------

_SELLO = "Anulada manualmente por usuario OPVALERIA@SUPRABOND.COM.UY"


def test_el_sello_de_anulacion_no_sale_en_la_factura():
    out = facturador._observaciones_con_adenda(_SELLO, "PLAZA ITALIA - OC #499107")
    assert "nulada" not in out
    assert out.startswith("PLAZA ITALIA - OC #499107")
    assert facturador.MACHETE_CUENTAS in out


def test_orden_cancelada_sin_adenda_igual_lleva_el_machete():
    out = facturador._observaciones_con_adenda(_SELLO, "")
    assert out == facturador.MACHETE_CUENTAS


def test_sello_pegado_al_machete_se_saca_y_el_machete_queda():
    obs = f"{facturador.MACHETE_CUENTAS} | {_SELLO}"
    out = facturador._observaciones_con_adenda(obs, "OC 123")
    assert "nulada" not in out
    assert facturador.MACHETE_CUENTAS in out
    assert out.startswith("OC 123")


def test_sello_en_otra_linea_tambien_se_saca():
    out = facturador._observaciones_con_adenda(f"{_SELLO}\nOtra cosa", "")
    assert "nulada" not in out
    assert "Otra cosa" in out


def test_un_texto_del_negocio_no_se_confunde_con_un_sello():
    """Solo se sacan los sellos de Contabilium, no lo que escribió una persona."""
    out = facturador._observaciones_con_adenda("Entregar por porton lateral", "")
    assert "Entregar por porton lateral" in out
    assert facturador.MACHETE_CUENTAS in out


def test_ventana_de_cruce_cubre_el_armado_mas_viejo():
    """4/12/2026: con 90 días fijos, 58 armados del 2-7/9 (ya facturados) se
    caían del cruce y aparecían como esperando factura."""
    from datetime import date
    import pandas as pd
    import facturador
    hoy = date(2026, 12, 4)
    viejos = pd.DataFrame({"timestamp": ["2026-09-02T14:00:00Z", "2026-12-04T10:00:00Z"]})
    dias = facturador.dias_para_cruzar(viejos, hoy)
    assert dias >= (hoy - date(2026, 9, 2)).days + 1
    assert dias == 93 + facturador.DIAS_MARGEN_CRUCE
    # Cola nueva o vacía: el piso de siempre.
    assert facturador.dias_para_cruzar(pd.DataFrame({"timestamp": ["2026-12-03T10:00:00Z"]}), hoy) == 90
    assert facturador.dias_para_cruzar(pd.DataFrame(), hoy) == 90
    # Un armado colgado de hace años no dispara una paginación infinita.
    assert facturador.dias_para_cruzar(pd.DataFrame({"timestamp": ["2023-01-01T00:00:00Z"]}), hoy) == 365
