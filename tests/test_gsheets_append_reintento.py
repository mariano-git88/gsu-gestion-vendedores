"""El log de auditoría ante errores transitorios de Google (503 del 9/12).

Un append que devuelve 503 puede haber llegado o no. Se reintenta, pero
releyendo antes para no duplicar filas.
"""
import sys
from pathlib import Path

import gspread
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gsheets  # noqa: E402


class _Resp:
    def __init__(self, code):
        self.status_code = code
        self.text = f'{{"error": {{"code": {code}, "message": "x"}}}}'

    def json(self):
        return {"error": {"code": self.status_code, "message": "x",
                          "status": "UNAVAILABLE"}}


def _err(code):
    return gspread.exceptions.APIError(_Resp(code))


class HojaFalsa:
    """`fallas`: lista de (código, llega) por intento de append."""

    def __init__(self, filas, fallas):
        self.filas = [list(f) for f in filas]
        self.fallas = list(fallas)
        self.appends = 0

    def get_all_values(self):
        # Sheets rellena con vacíos hasta el ancho de la grilla.
        return [f + ["", ""] for f in self.filas]

    def append_rows(self, rows, value_input_option=None):
        self.appends += 1
        if self.fallas:
            code, llega = self.fallas.pop(0)
            if llega:
                self.filas.extend(rows)
            raise _err(code)
        self.filas.extend(rows)


NUEVAS = [["2026-12-09T09:00:01", "DC", "Pedido 1", "00013955", ""],
          ["2026-12-09T09:00:02", "DC", "Pedido 2", "00013956", ""]]
VIEJA = [["2026-12-08T12:35:17", "DC", "Cimiliar", "00013953", ""]]


def _correr(hoja):
    gsheets._append_sin_duplicar(hoja, NUEVAS, dormir=lambda s: None)


def test_503_que_no_llego_se_reintenta():
    hoja = HojaFalsa(VIEJA, [(503, False)])
    _correr(hoja)
    assert hoja.filas == VIEJA + NUEVAS


def test_503_que_si_llego_no_duplica():
    hoja = HojaFalsa(VIEJA, [(503, True)])
    _correr(hoja)
    assert hoja.filas == VIEJA + NUEVAS
    assert hoja.appends == 1


def test_llego_a_medias_manda_solo_lo_que_falta():
    hoja = HojaFalsa(VIEJA + [NUEVAS[0]], [(503, False)])
    hoja.fallas = [(503, False)]
    _correr(hoja)
    assert hoja.filas == VIEJA + NUEVAS


def test_403_no_se_reintenta():
    hoja = HojaFalsa(VIEJA, [(403, False)])
    with pytest.raises(gspread.exceptions.APIError):
        _correr(hoja)
    assert hoja.appends == 1


def test_503_persistente_termina_fallando_y_es_transitorio():
    hoja = HojaFalsa(VIEJA, [(503, False)] * 10)
    with pytest.raises(gspread.exceptions.APIError) as e:
        _correr(hoja)
    assert gsheets.es_transitorio(e.value)
    assert hoja.filas == VIEJA


def test_clasificacion():
    assert gsheets.es_transitorio(_err(503))
    assert gsheets.es_transitorio(_err(429))
    assert not gsheets.es_transitorio(_err(403))
    assert not gsheets.es_transitorio(_err(404))
