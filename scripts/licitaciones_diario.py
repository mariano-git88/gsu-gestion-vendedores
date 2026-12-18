"""Licitaciones del Estado: corrida diaria.

Uso (desde la raíz del repo, usa .streamlit/secrets.toml):
    .venv/bin/python scripts/licitaciones_diario.py [--dias 7] [--seco]

Lee los llamados publicados en ARCE en los últimos `--dias` días, se queda
con los renglones de artículos que vende GSU (licitaciones_codigos.csv),
les busca el SKU candidato con su stock (VENTAS+MFLEX) y precio de lista, y
carga las filas nuevas en la tab `licitaciones` de la planilla [gsheets].
`--seco` no escribe nada.

Imprime un resumen JSON. Exit 1 si falló el feed o algún llamado no bajó:
un llamado que no se pudo leer NO cuenta como "sin coincidencias".
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import api_loader  # noqa: E402
import gsheets  # noqa: E402
import licitaciones as L  # noqa: E402

FEED_MES = "https://www.comprasestatales.gub.uy/ocds/rss/{a}/{m:02d}"
UA = {"User-Agent": "gsu-licitaciones/1.0"}


def _get(url: str, intentos: int = 3) -> requests.Response:
    ultimo = None
    for i in range(intentos):
        try:
            r = requests.get(url, headers=UA, timeout=60)
            if r.status_code == 200:
                return r
            ultimo = RuntimeError(f"HTTP {r.status_code}")
        except requests.RequestException as e:
            ultimo = e
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url}: {ultimo}")


def _meses(desde: datetime, hasta: datetime) -> list[tuple[int, int]]:
    out, a, m = [], desde.year, desde.month
    while (a, m) <= (hasta.year, hasta.month):
        out.append((a, m))
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return out


def _bajar_llamado(url: str):
    try:
        return url, L.parse_llamado(_get(url).json()), None
    except Exception as e:  # noqa: BLE001 — se reporta, no se traga
        return url, None, str(e)


def _productos(sec: dict) -> list[dict]:
    s = api_loader.obtener_token(sec["contabilium_client_id"], sec["contabilium_client_secret"])
    s, stock = api_loader.load_stock_depositos(s)
    s, df = api_loader.load_productos_api(s, stock_por_concepto=stock)
    return df[["sku", "nombre", "precio", "stock"]].to_dict("records")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dias", type=int, default=7)  # sobra margen: repetir no duplica
    ap.add_argument("--seco", action="store_true")
    a = ap.parse_args(argv)

    ahora = datetime.now(timezone.utc)
    desde = ahora - timedelta(days=a.dias)
    res = {"ventana_desde": desde.isoformat(timespec="minutes"), "seco": a.seco,
           "llamados_en_ventana": 0, "bajados": 0, "fallidos": [], "con_coincidencias": 0,
           "filas_detectadas": 0, "filas_nuevas": 0, "filas_ya_cargadas": 0,
           "oportunidades": []}

    try:
        tenders = {}
        for anio, mes in _meses(desde, ahora):
            for t in L.parse_rss(_get(FEED_MES.format(a=anio, m=mes)).text):
                if t["pub"] >= desde:
                    tenders[t["release_id"]] = t
    except Exception as e:  # noqa: BLE001
        res["error_feed"] = str(e)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 1
    res["llamados_en_ventana"] = len(tenders)

    with ThreadPoolExecutor(8) as ex:
        bajados = list(ex.map(_bajar_llamado, [t["url"] for t in tenders.values()]))
    llamados = [ll for _, ll, err in bajados if ll is not None]
    res["fallidos"] = [f"{u} ({err})" for u, ll, err in bajados if ll is None]
    res["bajados"] = len(llamados)

    sec = tomllib.load(open(RAIZ / ".streamlit" / "secrets.toml", "rb"))
    codigos = L.cargar_codigos(RAIZ / "licitaciones_codigos.csv")
    # Antes de pedirle el catálogo a Contabilium: ¿algún renglón es nuestro?
    relevantes = [ll for ll in llamados if any(it["codigo"] in codigos for it in ll["items"])]
    filas = []
    if relevantes:
        productos = _productos(sec)
        por_sku = {p["sku"]: p for p in productos}
        for ll in relevantes:
            filas += L.filas_llamado(ll, codigos, por_sku, productos, ahora)
    res["con_coincidencias"] = len({f["clave"].split("|")[0] for f in filas})
    res["filas_detectadas"] = len(filas)

    existentes = set() if a.seco else gsheets.read_claves_licitaciones(sec["gsheets"])
    nuevas = L.filas_nuevas(filas, existentes)
    res["filas_ya_cargadas"] = len(filas) - len(nuevas)
    if not a.seco:
        res["filas_nuevas"] = gsheets.append_licitaciones(sec["gsheets"], nuevas)
    else:
        res["filas_nuevas"] = len(nuevas)
    res["oportunidades"] = [
        {k: f[k] for k in ("clave", "cierre", "organismo", "articulo_estado", "cantidad",
                           "sku_1", "nombre_1", "score_1", "stock_sku_1", "alcanza",
                           "precio_lista_sin_iva", "total_lista", "url_llamado", "notas")}
        for f in sorted(nuevas, key=lambda f: f["cierre"])
    ]
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 1 if res["fallidos"] else 0


if __name__ == "__main__":
    sys.exit(main())
