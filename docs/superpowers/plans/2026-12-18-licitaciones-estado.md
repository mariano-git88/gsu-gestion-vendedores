# Licitaciones del Estado: detección diaria. Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** un comando diario que encuentra los llamados nuevos de ARCE con artículos que vende GSU y los carga en la planilla con stock, precio y SKU candidato.

**Architecture:** la lógica pura vive en `licitaciones.py`: parsear el feed y los llamados, filtrar por código, buscar candidatos y armar las filas. El I/O vive en `scripts/licitaciones_diario.py`: HTTP a ARCE, Contabilium vía `api_loader`, Sheets vía `gsheets`. Una tarea en la nube lo corre, revisa y manda el mail. Esa tarea es la fase 2 de este plan y no lleva tests.

**Tech Stack:** Python 3.12, requests, rapidfuzz, gspread (todo ya en `requirements.txt`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-18-licitaciones-estado-design.md`

## Global Constraints

- Feed: `https://www.comprasestatales.gub.uy/ocds/rss/AAAA/MM` (el `/ocds/rss` sin fecha cubre ~6 h: no sirve). Solo `<category>tender</category>`. Links `http://` → `https://`.
- Ventana: llamados con `pubDate` en los últimos `dias` días (default 3); si la ventana cruza de mes, leer los dos meses.
- Códigos nuestros: `licitaciones_codigos.csv` (copia de los 163 de Mariano: `codigo;rubro;descripcion`).
- Stock = VENTAS + MFLEX (`api_loader.load_stock_depositos`). Precio = `PrecioFinal`/1,22 (`load_productos_api`). Precio ≤ 1 = "sin precio" (las altas nuevas van a $0,01).
- Pestaña `licitaciones` en la planilla `[gsheets]`. Clave `id_llamado|renglon`. Nunca se reescribe una fila existente.
- Una página del feed o un llamado que no baja → error en el resumen y exit ≠ 0. Nunca "0 llamados" en silencio.

## Review Focus

1. Una corrida repetida el mismo día no duplica filas (clave ya presente → no se escribe).
2. Un llamado cuyo detalle da 404/500 se reporta como fallido, no se descarta como "sin coincidencias".
3. Un ítem sin `classification` o sin `quantity` no rompe el llamado entero.
4. Un SKU sin precio sale con precio vacío y aviso, no con 0.
5. Un llamado con cierre ya vencido no se carga.

---

### Task 1: parseo del feed y del llamado

**Files:** Create `licitaciones.py`, `tests/test_licitaciones.py`, `tests/fixtures/licitaciones/rss.xml`, `tests/fixtures/licitaciones/llamado.json` (recortes reales de ARCE).

**Interfaces — Produces:**
- `parse_rss(xml: str) -> list[dict]` → `{"release_id","url","pub": datetime(UTC),"categoria"}` (solo `tender`).
- `parse_llamado(release_json: dict) -> dict` → `{"id","titulo","descripcion","organismo","metodo","cierre": datetime|None,"url_pliego": str|None,"items":[{"renglon","codigo","descripcion","cantidad": float|None,"unidad"}]}`.

- [ ] Tests: `test_rss_solo_tender_y_https` (el fixture trae un `tender` y un `award`: sale 1, url empieza con https); `test_llamado_campos` (título "Compra Directa 130/2026", organismo "Intendencia de Río Negro", cierre 2026-12-21 10:00 UTC, 4 ítems, código "73469", cantidad 24 en el 3.º); `test_item_sin_clasificacion_no_rompe` (ítem sin `classification` → codigo None, el resto sigue).
- [ ] Correr: `.venv/bin/python -m pytest tests/test_licitaciones.py -q`. Tiene que FALLAR.
- [ ] Implementar con `xml.etree` y dict.get. `url_pliego` = el primer `documents[].url`.
- [ ] Correr de nuevo. Tiene que PASAR. Commit.

### Task 2: filtro, candidatos y filas

**Files:** Modify `licitaciones.py`, tests; Create `licitaciones_codigos.csv`.

**Interfaces:**
- `cargar_codigos(path) -> dict[str, str]` (codigo → rubro).
- `candidatos(descripcion: str, productos: list[dict], n=3) -> list[tuple[str, str, int]]` (sku, nombre, score) con `rapidfuzz.process.extract` y `fuzz.token_set_ratio` sobre texto normalizado (mayúsculas, sin tildes); score mínimo 50.
- `filas_llamado(llamado, codigos, productos_por_sku, productos, ahora) -> list[dict]` con una fila por renglón que tenga código nuestro. Columnas, en este orden: `clave, fecha_detectado, cierre, organismo, llamado, objeto, renglon, codigo_estado, articulo_estado, cantidad, unidad, rubro, sku_1, nombre_1, score_1, sku_2, sku_3, stock_sku_1, alcanza, precio_lista_sin_iva, total_lista, url_llamado, url_pliego, estado, precio_oferta, notas`. `estado`="Nueva"; `precio_oferta` y `notas` vacíos.
- Llamado con `cierre < ahora` → `[]`.

- [ ] Tests: `test_filtra_por_codigo`; `test_cerrado_no_entra`; `test_candidato_cinta_aisladora` (productos de prueba: "CINTA AISLADORA 3M 20MTS", "SILICONA NEUTRA" → top = cinta); `test_sin_precio_queda_vacio` (precio 0.01 → `precio_lista_sin_iva == ""`, `notas` contiene "sin precio"); `test_alcanza` (stock 30, cantidad 24 → "sí"; cantidad None → "?").
- [ ] Fallar → implementar → pasar → commit.

### Task 3: el comando diario

**Files:** Create `scripts/licitaciones_diario.py`; Modify `gsheets.py` (`append_licitaciones(gsheets_section, filas) -> int` y `read_claves_licitaciones(gsheets_section) -> set[str]`, sobre `_abrir_tab_log` y `_append_sin_duplicar`).

**Uso:** `.venv/bin/python scripts/licitaciones_diario.py [--dias 3] [--seco]`. `--seco` no escribe en la planilla.

Flujo: feeds del mes → ventana → bajar cada llamado (requests, 3 reintentos, 8 hilos) → filas → descartar claves ya presentes → append → imprimir un resumen JSON en stdout: `{"llamados_en_ventana","bajados","fallidos":[urls],"con_coincidencias","filas_nuevas","filas_ya_cargadas","oportunidades":[...]}`. Exit 1 si hay fallidos o falla el feed.

- [ ] Test: `test_append_licitaciones_no_duplica` (ws falso con una clave existente: escribe solo la nueva). Fallar → implementar → pasar.
- [ ] Prueba real: `--seco --dias 3`. Resumen coherente: llamados > 0, fallidos vacío, y por lo menos una coincidencia si octubre/noviembre traían ~60 por mes.
- [ ] Prueba real sin `--seco`; correrlo dos veces → la segunda vez, `filas_nuevas == 0`. Commit y push.

### Fase 2 (después del plan): tarea en la nube

Una tarea programada de L a V a las 8 UY, como la de ML UY, que corre el comando, revisa los candidatos con score bajo y los pliegos de los que tienen coincidencias, anota en `notas` y manda el mail a Mariano. Las credenciales van en el repo privado de credenciales. Se arma cuando el comando ande en real.
