# Licitaciones del Estado uruguayo: detección diaria — diseño

Aprobado por Mariano el 18/12/2026 ("3. OK").

## Para qué

GSU quiere venderle al Estado. Todos los días se publican ~50 llamados
en ARCE. Entre octubre y mediados de diciembre de 2026 hubo 3.449, y 129
pedían algo de nuestros rubros. Nadie los mira hoy. La herramienta los encuentra,
los cruza con lo que tenemos y deja cada oportunidad lista para decidir y
ofertar.

## Objetivos

- Todos los días (L-V, 8:00 UY) leer los llamados nuevos de ARCE.
- Quedarse con los renglones cuyo código del catálogo del Estado está en
  la lista de "lo que vendemos" (los 163 códigos que dejó Mariano en
  `Rubros RUPE candidatos 2026-12-18.csv`).
- Para cada renglón: SKU candidato de GSU, stock disponible (VENTAS +
  MFLEX), precio de lista sin IVA, costo (de `costos_historico`), margen,
  cantidad pedida, si alcanza el stock, fecha de cierre, link al pliego.
- Cargarlo en una pestaña `licitaciones` de la planilla de GSU con estado
  *Nueva → Ofertar / Descartar → Ofertada → Ganada / Perdida*.
- Mandar a Mariano un mail con las del día, ordenadas por cierre.

## No objetivos (por ahora)

- **Presentar la oferta en el SICE.** Es la fase 2 y tiene su propio plan.
  Primero hay que entrar al RUPE y al SICE (hoy el login pide un código
  que llega al mail de Valeria) y ver la pantalla de cotización. Decidido:
  arrancar con Mariano aprobando cada oferta.
- Inteligencia de adjudicaciones (quién ganó y a qué precio). Fase 3, con
  el mismo feed.
- Argentina.

## Anti-objetivos

- Un llamado que se pierde en silencio. Si el feed falla o una página no
  baja, la corrida lo dice en el mail; nunca "0 llamados hoy" por error.
- Un costo o stock faltante mostrado como 0. Faltante = vacío + aviso.
- Pisar el estado que una persona cambió en la planilla.
- Duplicar filas si la corrida se repite.

## Enfoques considerados

1. **Script determinístico + agente en la nube (elegido).** Un script en
   Python hace lo mecánico (feed, filtro por código, stock/precio/costo,
   planilla). Una tarea en la nube de Claude, como la de ML UY, lo corre,
   revisa los candidatos dudosos (descripciones genéricas, pliego que
   exige lote completo), lee el pliego de los que pasan y manda el mail.
   Lo mecánico queda testeado, y el criterio queda donde hace falta.
2. Solo agente, sin script: más flexible, pero no es reproducible ni
   testeable, y un error de lectura no se ve.
3. Solo script con cron (GitHub Actions): barato, pero no lee pliegos ni
   resuelve "trincheta sin tamaño" → muchas falsas oportunidades.

## Decisiones

- Fuente: `https://www.comprasestatales.gub.uy/ocds/rss` (últimos 500
  releases) + `/ocds/rss/AAAA/MM` para recuperar días perdidos. Solo
  releases de categoría `tender` (llamado nuevo). Detalle en
  `/ocds/release/llamado-{id}`.
- Filtro: código `classification.id` del ítem ∈ códigos nuestros.
- SKU candidato: similitud (rapidfuzz) entre la descripción del ítem y
  el nombre del producto en Contabilium, top 3. El agente elige o
  descarta; el script no decide solo.
- Precio de referencia: lista de Contabilium (`PrecioFinal`) sin IVA. El
  precio de oferta lo define Mariano por renglón (columna editable).
- Clave de fila: `id_llamado` + número de renglón. Reprocesar = no-op.
- Planilla: la de GSU que ya usan las apps (`gsheets.py`), pestaña nueva.

## Lo que queda al implementador

Nombres internos, formato exacto del mail, umbrales de similitud.
