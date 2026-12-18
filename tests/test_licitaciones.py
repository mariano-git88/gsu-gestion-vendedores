"""Tests de licitaciones.py (detección diaria de llamados de ARCE).

Fixtures: recortes reales del feed de ARCE del 17/12/2026 (llamado 1396264,
Intendencia de Río Negro, neumáticos).
"""
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import licitaciones as L

FIX = Path(__file__).parent / "fixtures" / "licitaciones"
UTC = timezone.utc


def _llamado_json():
    return json.loads((FIX / "llamado.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- Task 1

def test_rss_solo_tender_y_https():
    res = L.parse_rss((FIX / "rss.xml").read_text(encoding="utf-8"))
    assert len(res) == 1
    r = res[0]
    assert r["release_id"] == "llamado-1396264"
    assert r["url"] == "https://www.comprasestatales.gub.uy/ocds/release/llamado-1396264"
    assert r["pub"] == datetime(2026, 12, 17, 14, 20, 11, tzinfo=L.UY)


def test_llamado_campos():
    ll = L.parse_llamado(_llamado_json())
    assert ll["id"] == "1396264"
    assert ll["titulo"] == "Compra Directa 130/2026"
    assert ll["organismo"] == "Intendencia de Río Negro"
    # El feed dice 10:00Z, pero la web dice "hasta 21/12/2026 10:00hs": es hora UY.
    assert ll["cierre"] == datetime(2026, 12, 21, 10, 0, tzinfo=L.UY)
    assert ll["url_pliego"] == "http://www.comprasestatales.gub.uy/Pliegos/pedido_1396264.docx"
    assert len(ll["items"]) == 4
    assert ll["items"][0]["codigo"] == "73469"
    assert ll["items"][2]["cantidad"] == 24
    assert ll["items"][0]["unidad"] == "UNIDAD"


def test_item_sin_clasificacion_no_rompe():
    d = _llamado_json()
    del d["releases"][0]["tender"]["items"][0]["classification"]
    del d["releases"][0]["tender"]["items"][1]["quantity"]
    ll = L.parse_llamado(d)
    assert ll["items"][0]["codigo"] is None
    assert ll["items"][1]["cantidad"] is None
    assert ll["items"][2]["codigo"] == "73469"


# ---------------------------------------------------------------- Task 2

PRODUCTOS = [
    {"sku": "CA-20", "nombre": "CINTA AISLADORA 3M 20MTS NEGRA", "precio": 50.0, "stock": 30.0},
    {"sku": "SIL-N", "nombre": "SILICONA NEUTRA TRANSPARENTE 280ML", "precio": 120.0, "stock": 5.0},
    {"sku": "NEU-1", "nombre": "NEUMATICO PARA CARRETILLA", "precio": 0.01, "stock": 30.0},
    {"sku": "LIJ-1", "nombre": "LIJADORA ROTO ORBITAL GEX 125", "precio": 4353.0, "stock": 0.0},
    {"sku": "MEC-1", "nombre": "SET 34 PIEZAS MECHAS Y PUNTAS", "precio": 482.0, "stock": 0.0},
]
AHORA = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _con_codigo(codigo, descripcion="CINTA AISLADORA", cantidad=24):
    ll = L.parse_llamado(_llamado_json())
    ll = copy.deepcopy(ll)
    for it in ll["items"]:
        it["codigo"] = "999"
    ll["items"][2].update(codigo=codigo, descripcion=descripcion, cantidad=cantidad)
    return ll


def _filas(ll, ahora=AHORA):
    por_sku = {p["sku"]: p for p in PRODUCTOS}
    return L.filas_llamado(ll, {"1968": "Cintas"}, por_sku, PRODUCTOS, ahora)


def test_filtra_por_codigo():
    filas = _filas(_con_codigo("1968"))
    assert len(filas) == 1
    f = filas[0]
    assert f["clave"] == "1396264|3"
    assert f["rubro"] == "Cintas"
    assert f["cierre"] == "2026-12-21 10:00"   # tal cual la web del llamado
    assert f["estado"] == "Nueva"
    assert list(f) == L.COLUMNAS


def test_cerrado_no_entra():
    tarde = datetime(2026, 12, 22, tzinfo=UTC)
    assert _filas(_con_codigo("1968"), ahora=tarde) == []


def test_candidato_cinta_aisladora():
    c = L.candidatos("CINTA AISLADORA", PRODUCTOS)
    assert c[0][0] == "CA-20"
    assert all(s >= 50 for _, _, s in c)


def test_sin_precio_queda_vacio():
    f = _filas(_con_codigo("1968", descripcion="NEUMATICO PARA CARRETILLA"))[0]
    assert f["sku_1"] == "NEU-1"
    assert f["precio_lista_sin_iva"] == ""
    assert "sin precio" in f["notas"]


def test_alcanza():
    f = _filas(_con_codigo("1968", cantidad=24))[0]
    assert f["stock_sku_1"] == 30
    assert f["alcanza"] == "sí"
    assert f["total_lista"] == 1200.0
    f = _filas(_con_codigo("1968", cantidad=None))[0]
    assert f["alcanza"] == "?"


def test_sin_candidato():
    f = _filas(_con_codigo("1968", descripcion="XYZQWE"))[0]
    assert f["sku_1"] == ""
    assert "sin candidato" in f["notas"]


def test_cargar_codigos(tmp_path):
    p = tmp_path / "c.csv"
    p.write_text("codigo;rubro;descripcion\n1968;Cintas;CINTA AISLADORA\n", encoding="utf-8-sig")
    assert L.cargar_codigos(p) == {"1968": "Cintas"}


# ---------------------------------------------------------------- Task 3

class _WsFalso:
    def __init__(self, filas):
        self.filas = filas
        self.agregadas = []

    def get_all_values(self):
        return self.filas

    def col_values(self, n):
        return [f[n - 1] for f in self.filas]

    def append_rows(self, rows, value_input_option=None):
        self.agregadas.extend(rows)
        self.filas.extend(rows)


def test_filas_nuevas_no_duplica():
    ws = _WsFalso([L.COLUMNAS, ["1|1"] + [""] * (len(L.COLUMNAS) - 1)])
    filas = [dict.fromkeys(L.COLUMNAS, ""), dict.fromkeys(L.COLUMNAS, "")]
    filas[0]["clave"] = "1|1"
    filas[1]["clave"] = "2|1"
    nuevas = L.filas_nuevas(filas, {r[0] for r in ws.get_all_values()[1:]})
    assert [f["clave"] for f in nuevas] == ["2|1"]


def test_append_licitaciones_cero_no_es_vacio(monkeypatch):
    import gsheets
    ws = _WsFalso([L.COLUMNAS])
    monkeypatch.setattr(gsheets, "_abrir_tab_log", lambda *a, **k: ws)
    f = dict.fromkeys(L.COLUMNAS, "")
    f.update(clave="9|1", stock_sku_1=0, cantidad=24.0)
    assert gsheets.append_licitaciones({}, [f]) == 1
    fila = ws.agregadas[0]
    assert fila[0] == "9|1"
    assert fila[L.COLUMNAS.index("stock_sku_1")] == "0"
    assert fila[L.COLUMNAS.index("precio_oferta")] == ""


def test_read_claves(monkeypatch):
    import gsheets
    ws = _WsFalso([L.COLUMNAS, ["1|1"] + [""] * 25, ["2|3"] + [""] * 25])
    monkeypatch.setattr(gsheets, "_abrir_tab_log", lambda *a, **k: ws)
    assert gsheets.read_claves_licitaciones({}) == {"1|1", "2|3"}


def test_candidato_dudoso_se_marca():
    f = _filas(_con_codigo("1968", descripcion="CINTA DE TELA ADHESIVA NEGRA"))[0]
    assert f["score_1"] < L.SCORE_SEGURO
    assert "revisar" in f["notas"]
    assert f["stock_sku_1"] == "" and f["precio_lista_sin_iva"] == "" and f["alcanza"] == "?"
    f = _filas(_con_codigo("1968", descripcion="CINTA AISLADORA"))[0]
    assert f["score_1"] >= L.SCORE_SEGURO
    assert "revisar" not in f["notas"]


def test_sustantivo_no_confunde_lija_con_lijadora():
    assert all(sku != "LIJ-1" for sku, _, _ in L.candidatos("LIJA PARA LIJADORA ORBITAL", PRODUCTOS))


def test_sustantivo_plural():
    assert L.candidatos("JUEGO DE MECHAS", PRODUCTOS)[0][0] == "MEC-1"


def test_codigo_nuevo_entra_si_se_parece_mucho():
    filas = _filas(_con_codigo("777", descripcion="CINTA AISLADORA"))
    assert len(filas) == 1
    assert filas[0]["rubro"] == L.RUBRO_CODIGO_NUEVO
    assert "código nuevo" in filas[0]["notas"]
    assert _filas(_con_codigo("777", descripcion="LADRILLO DE CAMPO")) == []


def test_codigo_nuevo_regla_estricta():
    assert L.es_codigo_nuevo_nuestro("CAJA PARA HERRAMIENTAS", "CAJA DE HERRAMIENTAS TOOL BOX")
    assert L.es_codigo_nuevo_nuestro("MOCHILA", "MOCHILA PORTA HERRAMIENTAS BULIT 35CM")
    assert not L.es_codigo_nuevo_nuestro("ALGODON", "GUANTE SIN COSTURA ALGODON MOTEADO")
    assert not L.es_codigo_nuevo_nuestro("VASO", "PORTA VASO AQUALAF DE METAL CROMADO")
    assert not L.es_codigo_nuevo_nuestro("MEDIDOR DE PH", "MEDIDOR LÁSER DE 30 M GLM 30-23")
