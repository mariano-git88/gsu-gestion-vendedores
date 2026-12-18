"""Licitaciones del Estado uruguayo: lógica pura (sin red, sin planilla).

Lee el feed OCDS de ARCE, se queda con los renglones cuyo código del
catálogo del Estado está en la lista de lo que vende GSU
(`licitaciones_codigos.csv`) y arma una fila por renglón con el SKU
candidato, el stock y el precio de lista.

El I/O (HTTP, Contabilium, Google Sheets) vive en
`scripts/licitaciones_diario.py`. Diseño:
docs/superpowers/specs/2026-12-18-licitaciones-estado-design.md
"""
from __future__ import annotations

import csv
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from rapidfuzz import fuzz, process

UTC = timezone.utc
UY = ZoneInfo("America/Montevideo")
SCORE_MINIMO = 50
SCORE_SEGURO = 80   # debajo de esto el SKU candidato lo revisa una persona o el agente
SCORE_CODIGO_NUEVO = 85   # código fuera de la lista: entra solo si el parecido es alto
RUBRO_CODIGO_NUEVO = "(código nuevo)"
_NO_SUSTANTIVO = {"JUEGO", "SET", "KIT", "DE", "DEL", "LA", "EL", "LOS", "LAS", "PARA",
                  "CON", "Y", "EN", "TIPO", "X", "UN", "UNA", "A"}
PRECIO_MINIMO = 1.0   # las altas nuevas se cargan a $0,01: eso es "sin precio"

COLUMNAS = [
    "clave", "fecha_detectado", "cierre", "organismo", "llamado", "objeto",
    "renglon", "codigo_estado", "articulo_estado", "cantidad", "unidad",
    "rubro", "sku_1", "nombre_1", "score_1", "sku_2", "sku_3",
    "stock_sku_1", "alcanza", "precio_lista_sin_iva", "total_lista",
    "url_llamado", "url_pliego", "estado", "precio_oferta", "notas",
]

URL_LLAMADO = "https://www.comprasestatales.gub.uy/consultas/detalle/id/{id}"


# --------------------------------------------------------------- feed

def parse_rss(xml: str) -> list[dict]:
    """Ítems `tender` (llamado nuevo) del RSS de ARCE.

    El pubDate viene sin zona ("Thu, 17 Dec 2026 14:20:11") y es hora de
    Uruguay (la web del llamado muestra "Publicación: 17/12/2026 14:20hs").
    """
    raiz = ET.fromstring(xml)
    out = []
    for it in raiz.iter("item"):
        if (it.findtext("category") or "").strip() != "tender":
            continue
        url = (it.findtext("link") or "").strip().replace("http://", "https://", 1)
        pub = datetime.strptime((it.findtext("pubDate") or "").strip(),
                                "%a, %d %b %Y %H:%M:%S").replace(tzinfo=UY)
        out.append({"release_id": (it.findtext("guid") or "").strip(),
                    "url": url, "pub": pub, "categoria": "tender"})
    return out


def _fecha(iso: str | None) -> datetime | None:
    """OJO: ARCE pone "Z" pero la hora es de URUGUAY, no UTC. Verificado el
    18/12/2026: el llamado 1396264 trae endDate "2026-12-21T10:00:00Z" y su
    página dice "Recepción de ofertas hasta: 21/12/2026 10:00hs". Leerlo
    como UTC adelantaba todos los cierres 3 horas."""
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.rstrip("Z").split("+")[0])
    except ValueError:
        return None
    return d.replace(tzinfo=UY)


def _num(v) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_llamado(release_json: dict) -> dict:
    """Lo que nos importa de un release OCDS de llamado."""
    r = (release_json.get("releases") or [{}])[0]
    t = r.get("tender") or {}
    docs = t.get("documents") or []
    items = []
    for i, it in enumerate(t.get("items") or []):
        cl = it.get("classification") or {}
        items.append({
            "renglon": str(it.get("id") or i + 1),
            "codigo": str(cl["id"]) if cl.get("id") not in (None, "") else None,
            "descripcion": it.get("description") or cl.get("description") or "",
            "cantidad": _num(it.get("quantity")),
            "unidad": (it.get("unit") or {}).get("name") or "",
        })
    return {
        "id": str(t.get("id") or ""),
        "titulo": t.get("title") or "",
        "descripcion": t.get("description") or "",
        "organismo": (r.get("buyer") or t.get("procuringEntity") or {}).get("name") or "",
        "metodo": t.get("procurementMethodDetails") or "",
        "cierre": _fecha((t.get("tenderPeriod") or {}).get("endDate")),
        "url_pliego": docs[0].get("url") if docs else None,
        "items": items,
    }


# --------------------------------------------------------------- cruce

def cargar_codigos(path) -> dict[str, str]:
    """codigo del catálogo del Estado → rubro GSU."""
    with open(Path(path), encoding="utf-8-sig", newline="") as fh:
        return {r["codigo"].strip(): r["rubro"].strip()
                for r in csv.DictReader(fh, delimiter=";") if (r.get("codigo") or "").strip()}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(s.upper().split())


def _formas(token: str) -> set[str]:
    """El token y sus singulares posibles (MECHAS→MECHA, ALICATES→ALICATE/ALICAT)."""
    f = {token}
    if len(token) > 3 and token.endswith("S"):
        f.add(token[:-1])
        if token.endswith("ES"):
            f.add(token[:-2])
    return f


def _sustantivo(descripcion: str) -> set[str]:
    """Formas del primer sustantivo de la descripción del Estado
    ("JUEGO DE MECHAS" → MECHAS/MECHA). Vacío si no hay."""
    for t in _norm(descripcion).replace("/", " ").replace("-", " ").split():
        if t not in _NO_SUSTANTIVO and not t.isdigit():
            return _formas(t)
    return set()


def _tokens(texto: str) -> set[str]:
    out = set()
    for t in _norm(texto).replace("/", " ").replace("-", " ").split():
        out |= _formas(t)
    return out


def es_codigo_nuevo_nuestro(descripcion: str, nombre_producto: str) -> bool:
    """Regla estricta para un código que NO está en la lista: el sustantivo
    del Estado es la PRIMERA palabra del producto y todas las palabras del
    Estado están en el nombre. Medido sobre oct-nov 2026: sin esto,
    "ALGODON" traía guantes de algodón, "VASO" un porta vaso y "MEDIDOR DE
    PH" un medidor láser."""
    palabras = [t for t in _norm(descripcion).replace("/", " ").replace("-", " ").split()
                if t not in _NO_SUSTANTIVO and not t.isdigit()]
    nombre = _norm(nombre_producto).replace("/", " ").replace("-", " ").split()
    if not palabras or not nombre:
        return False
    if not (_formas(palabras[0]) & _formas(nombre[0])):
        return False
    tok = _tokens(nombre_producto)
    return all(_formas(p) & tok for p in palabras)


def candidatos(descripcion: str, productos: list[dict], n: int = 3) -> list[tuple[str, str, int]]:
    """Top `n` productos de GSU por parecido de nombre (sku, nombre, score).

    El producto tiene que contener el sustantivo principal de lo que pide el
    Estado como palabra entera: "LIJA PARA LIJADORA ORBITAL" no puede
    proponer una LIJADORA, y "CINTA ADHESIVA DE TELA" no puede proponer un
    ADHESIVO DE CONTACTO (casos reales del 18/12/2026)."""
    clave = _sustantivo(descripcion)
    nombres = {i: _norm(p["nombre"]) for i, p in enumerate(productos)}
    res = process.extract(_norm(descripcion), nombres, scorer=fuzz.token_set_ratio,
                          limit=50, score_cutoff=SCORE_MINIMO)
    out = []
    for _, s, i in res:
        tokens = set()
        for t in nombres[i].replace("/", " ").replace("-", " ").split():
            tokens |= _formas(t)
        if clave and not (clave & tokens):
            continue
        out.append((productos[i]["sku"], productos[i]["nombre"], int(round(s))))
        if len(out) == n:
            break
    return out


def _fmt(dt: datetime | None) -> str:
    """Hora de Uruguay: es la que figura en el pliego y la que se lee."""
    return dt.astimezone(UY).strftime("%Y-%m-%d %H:%M") if dt else ""


def filas_llamado(llamado: dict, codigos: dict[str, str], productos_por_sku: dict[str, dict],
                  productos: list[dict], ahora: datetime) -> list[dict]:
    """Una fila por renglón con código nuestro, más los renglones con un
    código fuera de la lista cuyo artículo se parece mucho a uno nuestro
    (la lista salió de 2,5 meses de llamados y no tiene todo). Llamado ya
    cerrado → []."""
    if llamado["cierre"] is not None and llamado["cierre"] < ahora:
        return []
    filas = []
    for it in llamado["items"]:
        notas = []
        rubro = codigos.get(it["codigo"] or "")
        cand = candidatos(it["descripcion"], productos)
        if rubro is None:
            if not cand or cand[0][2] < SCORE_CODIGO_NUEVO \
                    or not es_codigo_nuevo_nuestro(it["descripcion"], cand[0][1]):
                continue
            rubro = RUBRO_CODIGO_NUEVO
            notas.append("código nuevo: revisar y, si es nuestro, sumarlo a la lista")
        sku1, nom1, sc1 = cand[0] if cand else ("", "", "")
        p = productos_por_sku.get(sku1) if sku1 else None
        if not cand:
            notas.append("sin candidato en el catálogo")
        elif sc1 < SCORE_SEGURO:
            # Con un candidato dudoso, su stock y precio serían datos de OTRO
            # producto: un "no alcanza" falso invita a descartar el renglón.
            notas.append("candidato dudoso: revisar (sin stock ni precio hasta confirmar)")
            p = None
        stock = p.get("stock") if p else None
        precio = p.get("precio") if p else None
        if p and (precio is None or precio <= PRECIO_MINIMO):
            notas.append("SKU sin precio de lista")
            precio = None
        cant = it["cantidad"]
        if stock is None or cant is None:
            alcanza = "?"
        else:
            alcanza = "sí" if stock >= cant else "no"
        filas.append({
            "clave": f'{llamado["id"]}|{it["renglon"]}',
            "fecha_detectado": ahora.astimezone(UY).strftime("%Y-%m-%d"),
            "cierre": _fmt(llamado["cierre"]),
            "organismo": llamado["organismo"],
            "llamado": llamado["titulo"],
            "objeto": llamado["descripcion"],
            "renglon": it["renglon"],
            "codigo_estado": it["codigo"],
            "articulo_estado": it["descripcion"],
            "cantidad": cant if cant is not None else "",
            "unidad": it["unidad"],
            "rubro": rubro,
            "sku_1": sku1, "nombre_1": nom1, "score_1": sc1,
            "sku_2": cand[1][0] if len(cand) > 1 else "",
            "sku_3": cand[2][0] if len(cand) > 2 else "",
            "stock_sku_1": stock if stock is not None else "",
            "alcanza": alcanza,
            "precio_lista_sin_iva": round(precio, 2) if precio is not None else "",
            "total_lista": round(precio * cant, 2) if precio is not None and cant is not None else "",
            "url_llamado": URL_LLAMADO.format(id=llamado["id"]),
            "url_pliego": llamado["url_pliego"] or "",
            "estado": "Nueva",
            "precio_oferta": "",
            "notas": "; ".join(notas),
        })
    return filas


def filas_nuevas(filas: list[dict], claves_existentes: set[str]) -> list[dict]:
    """Las que todavía no están en la planilla (y sin repetir entre sí)."""
    vistas = set(claves_existentes)
    out = []
    for f in filas:
        if f["clave"] not in vistas:
            vistas.add(f["clave"])
            out.append(f)
    return out
