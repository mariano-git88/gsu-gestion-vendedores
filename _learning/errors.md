# Errores — Gestión de Vendedores GSU

Append-only. Cada entrada documenta un error real (mío o de Mariano) que
vale la pena no repetir, con el contexto de cómo apareció y cómo lo
detectamos a tiempo.

---

## 2026-04-10 — Case-sensitivity de carpetas: WSL/OneDrive vs Linux

**Qué pasó:** Mariano creó una carpeta para los assets desde el Explorer
de Windows, llamándola `Assets` (con A mayúscula). Cuando inspeccioné
el disco desde WSL, todo parecía OK porque WSL en `/mnt/c/...` es
**case-insensitive** (hereda la convención de Windows). Pero git, que
sí registra el case real, la trackeaba como `assets` (lowercase).

Si yo hubiera escrito en `theme.py` el path `Path(__file__).parent /
"Assets" / "logo.png"` (mayúscula) y hubiéramos hecho push, hubiera
**funcionado en local pero roto en producción**. Streamlit Cloud corre
en Linux real, donde el case sí importa, y el archivo `Assets/logo.png`
literalmente no existe — solo `assets/logo.png`.

**Cómo lo detecté:** después de escribir el código con `"Assets"`, antes
de avisarle a Mariano que pushee, corrí `git status` y vi que git mostraba
la carpeta como `assets/` lowercase. El mismo `git ls-files` confirmó.
Comparé contra mi código y vi el mismatch.

**Cómo lo arreglé:** cambié el path en `theme.py` a `"assets"` (lowercase)
para que coincida con lo que git tiene tracked. Confirmé con
`Path.exists()` que sigue resolviendo OK localmente (porque WSL es
case-insensitive de todas formas).

**Lección operativa:**
1. **Antes de pushear cualquier path con asunción de case, correr
   `git status` y `git ls-files`** para ver el case real. No confiar
   en `ls` desde WSL.
2. **Linux es case-sensitive, Windows/WSL en /mnt/c no.** Cualquier
   archivo o carpeta que se referencie por path en código tiene que
   estar en lowercase o coincidir EXACTO con el case que git registró.
3. **Si Mariano dice "creé la carpeta X"**, antes de usar ese nombre
   en código, verificar el case real con git, no asumir lo que él dijo.

**Aplicación general:** vale para cualquier asset, fixture, módulo Python,
template HTML, etc. El riesgo es alto y silencioso (rompe solo en deploy).

---

## 2026-04-10 — Dependencias ocultas: pandas Styler.background_gradient requiere matplotlib

**Qué pasó:** al implementar la vista `views/analisis.py` (sub-tanda B
de la tab "Análisis"), usé `Styler.background_gradient(cmap='RdYlGn')`
para colorear la matriz de penetración por sub-rubro y `cmap='Greys'`
para el heatmap cliente×sub-rubro. Localmente funcionaba perfecto.

**Smoke test que lo dejó pasar:** corrí `streamlit run --headless` y
verificó HTTP 200, sin errores. PERO el headless run **solo verifica
que el app arranque y sirva la pantalla de login**. Las vistas que viven
adentro de tabs no se renderizan hasta que el usuario sube las planillas
y navega a la tab. Por eso el ImportError de matplotlib NUNCA se disparó
en mi smoke test — solo apareció en producción cuando Mariano cargó las
planillas reales y entró a la tab "Análisis".

**Por qué funcionaba local:** mi entorno local tenía matplotlib instalado
por casualidad (probablemente como dependencia transitiva de algún otro
paquete que tengo instalado en mi venv personal). Streamlit Cloud, en
cambio, solo instala lo que está explícitamente en `requirements.txt`.
matplotlib NO estaba ahí. → ImportError silencioso hasta el primer uso.

**El error en producción:** múltiples lugares de la vista Análisis
mostraban una traza interminable terminando en
`pandas/io/formats/style.py:_background_gradient → import matplotlib →
ImportError`.

**Cómo lo arreglé:** reemplacé las dos llamadas a `background_gradient`
por helpers locales (`_color_for_pct` y `_make_grey_scale`) que calculan
los colores manualmente con interpolación lineal en stdlib + pandas.
Cero dependencia de matplotlib. La alternativa de agregar `matplotlib`
a `requirements.txt` se descartó: 30+ MB de dependencia para usar 2
funciones de gradiente es desproporcionado, y matplotlib trae sus
propias dependencias transitivas que pueden traer otros problemas en
deploys futuros.

**Lecciones operativas:**

1. **`streamlit run --headless` NO valida vistas que viven dentro de
   tabs.** Solo valida que el módulo se importe y la pantalla inicial
   sirva. Para validar el contenido de las tabs hay que **ejecutar
   manualmente el código de las views con datos sintéticos**, hasta el
   punto de generar el output (HTML del Styler, render del componente,
   etc.). El smoke test "arranca el app" da una falsa sensación de
   seguridad.

2. **`pandas.Styler` tiene varias dependencias OPCIONALES** que pandas
   solo importa cuando se las invoca:
   - `matplotlib` para `background_gradient()`, `bar()`
   - `jinja2` para `to_html()` y casi todo el rendering
   - Posiblemente más en versiones futuras
   Si vamos a usar Styler, conviene **listar explícitamente jinja2 en
   requirements.txt** (Streamlit ya lo incluye, pero por si acaso) y
   **evitar las funciones que requieren matplotlib** salvo que matplotlib
   ya sea parte legítima del proyecto.

3. **Funciones seguras de Styler que NO requieren matplotlib**:
   - `Styler.format()` — formato de strings, OK
   - `Styler.applymap(func)` o `Styler.map(func)` — celda por celda con
     función custom, OK
   - `Styler.apply(func, axis=...)` — fila/columna/tabla con función
     custom, OK
   - `Styler.set_properties()` — properties CSS estáticas, OK

4. **Funciones peligrosas que SÍ requieren matplotlib** (evitar o
   listarlas explícitamente como dependencia):
   - `Styler.background_gradient()`
   - `Styler.bar()`
   - `Styler.text_gradient()`

5. **Regla operativa para futuras visualizaciones**: si necesito
   gradientes de color en una tabla, **escribo helpers manuales** con
   interpolación lineal en RGB en lugar de usar las funciones built-in
   de pandas. Más código pero deploy garantizado y sin sorpresas.

**Aplicación general:** cualquier librería con "optional dependencies"
puede romper en deploy si solo se prueba en un entorno donde esas
dependencias ya están casualmente instaladas. **Pinear explícitamente
las dependencias** en requirements.txt y **probar en un entorno limpio**
(idealmente un Docker o un venv recién creado) elimina el riesgo.

---

## 2026-04-10 — Styler.applymap removido en pandas 3.x (segundo round del mismo bug)

**Qué pasó:** después de arreglar el problema de matplotlib (entrada
anterior) reemplazando `background_gradient` por styling manual, usé
`Styler.applymap(...)` para aplicar las funciones de color celda por
celda. Funcionaba sintácticamente y mi entorno local no protestó. Pero
al desplegar a Streamlit Cloud (pandas 3.x), la tab "Análisis" volvió a
romper con `AttributeError: 'Styler' object has no attribute 'applymap'`.

**Causa:** `Styler.applymap` fue **renombrado** a `Styler.map` en
pandas 2.1 (donde quedó como deprecated alias). En **pandas 3.x lo
eliminaron del todo**. Streamlit Cloud está corriendo Python 3.14 +
pandas 3.x, mientras que mi entorno local tiene pandas 2.x donde
`applymap` todavía existe (con DeprecationWarning silencioso).

**Cómo lo arreglé:** reemplacé `pivot.style.applymap(...)` y
`heat.style.applymap(...)` por `pivot.style.map(...)` y
`heat.style.map(...)`. Cambio puramente cosmético, misma funcionalidad,
soportado en pandas 2.1+.

**Lección operativa adicional:**

1. **Cuando dudo entre dos nombres de API en pandas, elegir el más
   reciente**. Pandas tiene un montón de pares "viejo nombre / nuevo
   nombre" donde el viejo está deprecated y va a desaparecer:
   - `Styler.applymap` → `Styler.map` (desde 2.1)
   - `df.append()` → `pd.concat()` (removido en 2.0)
   - `df.iteritems()` → `df.items()` (removido en 2.0)
   - `df.ix[]` → `df.loc[]` o `df.iloc[]` (removido hace años)

2. **Mi entorno local NO es referencia confiable** para validar que el
   código va a funcionar en producción. Tengo un mix de versiones que
   no necesariamente coincide con Streamlit Cloud. **La única validación
   real es probar en producción** (o en un entorno Docker que replique
   exactamente el de Streamlit Cloud).

3. **El smoke test "streamlit headless + HTTP 200" sigue siendo
   insuficiente** para detectar este tipo de bugs. Solo valida import +
   primera pantalla, no el código que vive dentro de las tabs. Para
   cambios en views/, el único test confiable es ejecutar la función
   `render()` directamente con datos sintéticos y verificar que NO
   levanta excepciones — pero eso requiere una sesión de Streamlit
   activa, lo cual es complicado fuera del runtime real.

4. **Patrón recomendado** para futuros cambios visuales: **commit + push
   + verificación inmediata en producción**. No esperar a "validar todo
   junto" porque cada bug nuevo solo aparece cuando lo provocás. Acumular
   cambios sin probar los multiplica.

**Aplicación general:** APIs deprecated en librerías populares casi
siempre **se eliminan eventualmente**. Si una librería te dice "esto
está deprecated, usá la otra", tomalo en serio: **migrá ahora**, no
cuando la versión nueva rompa tu deploy.

---

## 2026-04-17 — Firma inconsistente entre loaders API

**Qué pasó:** durante Tanda B (loaders API), implementé
`load_productos_api` y `load_combos_api` con un parámetro opcional
`conceptos_items: list[dict] | None = None` para permitir reutilizar
el pull de `/api/conceptos/search` cuando ambos se llaman en
sucesión. Pero `load_clientes_api` se quedó con la firma original,
**sin el parámetro equivalente** `clientes_items`.

Al escribir `_api_sync_maestros` en `app.py` (Tanda E), le pasé
`clientes_items=clientes_items` a `load_clientes_api` — porque
mentalmente ya había asumido simetría con los otros loaders. Al
correr `streamlit run app.py` y tocar "Sincronizar", crasheó con:

```
TypeError: load_clientes_api() got an unexpected keyword argument
'clientes_items'
```

**Cómo lo detectamos:** Mariano lo reportó desde el navegador apenas
tocó el botón Sincronizar en la primera prueba local. El stack
trace apuntaba directo a la línea ofensora, muy fácil de diagnosticar.

**Cómo lo arreglé:** agregué el parámetro `clientes_items` a
`load_clientes_api` para que la firma quede simétrica con los otros
dos loaders. El cambio preservó retrocompatibilidad (default `None`,
hace el pull interno si no se pasa) y eliminó el error sin tocar el
caller.

**Lecciones operativas:**

1. **Cuando un patrón de API (firma, parámetros opcionales,
   convenciones) aparece en dos o más funciones relacionadas, aplicarlo
   a TODAS las funciones hermanas al mismo tiempo.** El "fácil ahorro"
   de no aplicarlo a la que parece que no lo necesita hoy se paga
   cuando mañana sí lo necesita, y el usuario del módulo asume simetría
   que no existe.

2. **Los tests programáticos `if __name__ == "__main__"` del
   api_loader no detectaron este bug** porque el self-test llamaba a
   `load_clientes_api` sin el parámetro. Solo el caller de `app.py`
   lo pasaba. Para futuros cambios de firmas, conviene invocar las
   funciones en el self-test con todas las combinaciones de parámetros
   que el app real usa.

3. **La validación local con `streamlit run` es barata y detecta
   estos errores al instante.** Justifica la molestia de configurar el
   venv + secrets cuando los cambios tocan lógica de carga.

**Aplicación general:** si sos el autor de una familia de funciones
(ej. `load_X_api` para varias entidades), tomate 30 segundos extra
para revisar que las firmas sean simétricas antes de declarar "hecho".

---

## 2026-04-17 — Comparar vs xlsx del mes equivocado: teoría errónea sobre "GSU es subset de Suprabond"

**Qué pasó:** durante Tanda C.3 corrí por primera vez
`comparar_api_vs_xlsx.py` para validar que `load_fc_api` producía los
mismos números que `data_loader.load_fc()` sobre el xlsx de marzo
2026. Los resultados mostraron diferencias **enormes**:

```
Filas:       xlsx=957    api=3158    diff=+2201
Monto total: xlsx=1.4M   api=3.9M    diff=+180%
```

Mi hipótesis inmediata: "la cuenta de Contabilium contiene TODO el
Grupo Suprabond Uruguay, y GSU es solo una unidad de negocio dentro
del grupo. El xlsx ya viene prefiltrado por GSU, la API nos devuelve
todo". Argumenté con evidencia circunstancial (documentos únicos
171 vs 444, observaciones que mencionan "GRUPO SUPRABOND URUGUAY",
etc.) y le pedí a Mariano que identificara cómo distinguir GSU del
resto (PuntoVenta específico, Inventario, tags, etc.).

**Qué era en realidad:** el xlsx `fc_mensual.xlsx` que Mariano tenía
en la carpeta de exploración era de **un mes anterior** (abril
parcial), no de marzo 2026 cerrado. Mariano lo reemplazó por el
correcto y la comparación siguiente cuadró al centavo:
`FAC, NCF, TIK` idénticos, monto total con diff de $0.00.

**Cómo lo detectamos:** Mariano supo inmediatamente al leer mi
hipótesis: "Actualizo el archivo. Probá de nuevo". Tras el update,
los números cuadraron y la "teoría del subset" se cayó sola.

**Lección operativa:**

Antes de construir teorías elaboradas sobre discrepancias de datos,
**verificar con el dueño de los datos que la entrada sea la que
yo creo que es**. Una pregunta simple y directa
("¿este archivo es el mes correcto?") ahorra media hora de
especulación que después se demuestra equivocada.

En particular, cuando los números difieren por un factor redondo
(~3x es sospechoso para una diferencia de mes, porque el mes tiene
~30 días y la ventana del rango puede solaparse distinto), **esa es
la señal #1 de que la entrada no es la esperada**, no de un bug
estructural.

**Aplicación general:** "la entrada está mal" es siempre la primera
hipótesis a testear en un debug de datos, y cuesta casi nada
falsearla/confirmarla (una pregunta al operador o un
`print(df.head())`). Construir teorías de arquitectura antes de
verificar la entrada desperdicia tiempo y desvía la conversación.


---

## 2026-04-18 — Cache stale de `@st.cache_data` tras enriquecer un schema

**Qué pasó:** ocurrió dos veces el mismo patrón, una al agregar los
campos de cobranzas (`saldo`, `fecha_vencimiento`) al parser de
`load_fc_api`, y otra al agregar `stock` al parser de
`load_productos_api`:

1. Deployamos el código nuevo a Streamlit Cloud.
2. Mariano tocó "Sincronizar" esperando ver los campos nuevos.
3. Las nuevas tabs (Cobranzas, Inventario) mostraban el mensaje
   "no hay datos" a pesar de que sí había sync OK.

**Causa raíz:** `@st.cache_data(ttl=3600)` sobre `_api_sync_fc` y
`@st.cache_data(ttl=3600)` sobre `_api_sync_maestros` hashean solo
los **parámetros de entrada** (fecha_desde/fecha_hasta o nada
respectivamente), no el código de la función. Al tocar Sincronizar
con los mismos rangos de la vez anterior, Streamlit devuelve el
DataFrame cacheado — **sin las columnas nuevas** que el código nuevo
agregaría si corriera.

En **Streamlit Cloud**, al push de GitHub el proceso reinicia y
vacía los caches automáticamente, así que en teoría esto no debería
pasar. Pero pasó — probablemente porque Mariano había sincronizado
muy recientemente antes del deploy y el estado se mantuvo en
session_state o el restart no fue completo. No pude reproducirlo
consistentemente.

**Cómo detectamos:** la vista de la nueva tab chequeaba
`"saldo" not in df.columns` (o `"stock" not in df.columns`) y
mostraba un mensaje genérico "No hay datos, tocá Sincronizar". Ese
mensaje era **engañoso** — Mariano ya había sincronizado y no tenía
forma de saber que el fix era el Resync forzado.

**Fix operativo:** separar el check de "df vacío" del check de
"schema mismatch" en la vista, y para el segundo mostrar un mensaje
específico: *"El sync cacheado no tiene los campos de X. Tocá
'Resync forzado (bypass caché)' en la sidebar y volvé a Sincronizar."*

**Fix que NO hicimos pero queda pendiente si vuelve a pasar:** hacer
el cache key del sync más defensivo incluyendo una firma del schema
esperado. Opción concreta: después de `_api_sync_fc` o
`_api_sync_maestros`, comparar las columnas del DF devuelto contra
una lista de columnas esperadas (constante en el módulo); si hay
mismatch, hacer `func.clear()` y retry. Agrega una línea de lógica
defensiva y evita que el usuario tenga que pensar en limpiar caché.

**Lecciones para el futuro:**

- **Cada vez que cambiemos el schema producido por un loader cacheado**
  (agregar columnas al DataFrame de API), sumar un mensaje específico
  en las vistas que consumen las columnas nuevas, para que el usuario
  sepa qué hacer cuando el cache no tenga las columnas.
- **No asumir que el redeploy limpia cache**. Aunque en teoría
  debería, en la práctica apareció este problema 2 veces. Defensivo =
  mensaje específico + opción Resync forzado muy visible.
- **Si aparece una 3ra vez**, implementar el schema-signature check
  en vez de solo el mensaje — el patrón se vuelve costoso de explicar
  al usuario cada vez que se agregan columnas.

---

## 2026-05-01 — gspread requiere Google Drive API además de Google Sheets API

**Qué pasó:** durante el discovery de Sprint B (Comisiones, persistencia
en Google Sheet), creé el Service Account, le di permiso al Sheet,
habilité Google Sheets API y corrí el smoke. Falló con
`PermissionError`/`403` que el mensaje no era obvio.

La mayoría de tutoriales de `gspread` listan solo "Google Sheets API"
como prerequisito. **Pero `gspread` también necesita Google Drive API
habilitada** porque internamente lista archivos para resolver el sheet
por nombre o URL. Sin Drive API, falla aunque Sheets API esté OK.

**Fix:** habilitar Google Drive API en la consola del proyecto GCP.

**Lección:** cuando arranque un nuevo proyecto Google con Service Account
para Sheets, habilitar **ambas APIs de entrada**: Sheets API + Drive API.
No esperar al PermissionError para descubrirlo.

---

## 2026-05-05 — Schema desactualizado en doc Postman pública: el JSON exportado miente

**Qué pasó:** Sprint C (facturación masiva) pasó por 3 planes hasta cerrar:
descartamos API REST en discovery por endpoints inventados que no existían,
luego diseñamos un userscript Tampermonkey leyendo el HAR del backoffice
(*plan B*), y por último Contabilium nos linkeó la doc oficial Postman.
Probamos el workflow oficial `POST /api/comprobantes/crear` →
`GET /api/comprobantes/emitirFE` y respondía **HTTP 500
NullReferenceException** persistente con cualquier orden y con cualquier
combinación de campos.

Iteré 6 veces ajustando el body sin progreso (TipoConcepto, FechaVencimiento,
TipoDeCambio, IdComprobanteAsociado, IdConcepto null vs "", TipoFc FAC vs
FCE) hasta que Mariano me pasó el **PDF oficial** de la API. Ahí descubrí
que **el JSON exportado de la colección Postman pública dice
`"IDCondicionVenta": 249618` (integer), pero el PDF dice
`"CondicionVenta": "<nombre del combo>"` (string)**. Cambié el campo y el
endpoint respondió 200 al primer intento.

**Fix:** mandar `"CondicionVenta"` (string nombre) en lugar de
`"IDCondicionVenta"` (integer ID). Resolver el nombre con un GET previo
a `/api/usuarios/condicionesVenta` y matchear por ID.

**Lección operativa:**
1. **No confiar en el JSON exportado de una colección Postman pública** como
   fuente de verdad cuando exista una doc oficial paralela (PDF, Swagger,
   página web). El JSON puede arrastrar bugs viejos que la doc humana ya
   corrigió. Si hay conflicto entre formatos de la misma doc, el formato
   más curado por humanos suele ser el correcto.
2. **HTTP 500 con NullReferenceException** en una API .NET sugiere que el
   handler intenta leer un campo del body con un tipo que no encuentra
   (probablemente un cast o una llamada a método sobre null). Cuando aparece,
   sospechar de **diferencia de tipo en algún campo** (string esperado /
   integer enviado, etc.) antes de seguir variando valores.
3. **Si una iteración de body falla persistentemente con error genérico
   .NET**, parar después de 2-3 iteraciones y buscar otra fuente de
   documentación antes de seguir adivinando. Cada iteración con error
   genérico es información casi cero — el budget de iteraciones se quema
   sin progreso.

**Aplicación general:** vale para cualquier integración con API .NET donde
el handler abstraiga errores en un mensaje genérico. Y para Contabilium
específicamente: **el PDF oficial es la fuente de verdad por encima del
Postman público**.

---

## 2026-05-05 — Subpaths decorativos en API .NET: probar paths idénticos antes de confiar en un endpoint

**Qué pasó:** validado el workflow de emisión vía API REST, quedaba el
caveat de que la orden de venta nunca se vincula al comprobante (sigue
con `Estado: Pendiente` e `IDComprobante: 0` después de emitir). Hice un
discovery probando endpoints inventados con nombres lógicos:

- `POST /api/ordenesventa/marcarFacturada?id=&idComprobante=`
- `POST /api/ordenesventa/facturar?id=&idComprobante=`
- `POST /api/ordenesventa/vincular?id=&idComprobante=`
- `POST /api/ordenesventa/asociarComprobante?id=&idComprobante=`

Probados primero con id falso (999999999), los 4 respondieron exactamente
el mismo mensaje: HTTP 400 "La orden de venta no existe". **Esa señal de
que las 4 daban el mismo response debió haberme alertado** — si fueran
endpoints distintos, las respuestas variarían. Pero asumí que cada uno
podía ser un endpoint propio con misma validación inicial.

Avancé con `POST .../marcarFacturada?id=2023292&idComprobante=2268948`
contra la orden real. **Respondió HTTP 200 con body `true` y CANCELÓ la
orden silenciosamente.** Los siguientes 3 fallaron con "La orden ya se
encuentra cancelada", confirmando que el primero ya había hecho daño.

**Diagnóstico:** el handler de `/api/ordenesventa/<cualquier-cosa>?id=` es
un **alias genérico de `POST /api/ordenesventa/Cancel?id=`**. El subpath
después de `/ordenesventa/` se descarta. Los nombres son decorativos.

**Lección operativa:**
1. **Cuando dos paths con nombres distintos producen exactamente la misma
   respuesta**, no son endpoints distintos — es un handler genérico que
   ignora el subpath. **Antes de hacer escritura real**, probar 2-3 nombres
   absurdos (ej. `/api/ordenesventa/asdfasdf?id=`) y comparar. Si dan el
   mismo response, es fallback handler.
2. **APIs .NET con MVC routing por defecto** mapean cualquier
   `/api/<recurso>/<algo>` al action principal del controller. El `<algo>`
   se interpreta como parámetro de ruta o se descarta. No es endpoint
   propio salvo que esté explícitamente declarado.
3. **El historial de Contabilium con este patrón ya estaba documentado**:
   sesión 12 ya había encontrado que `POST /api/ordenesventa/facturar`
   cancela la orden. **Releer las memorias de discovery anterior antes de
   probar endpoints nuevos** evita recaer en el mismo error.

**Daño causado:** orden 2023292 (FERRETERIA, $7903 UYU) quedó cancelada
en Contabilium. La factura FAC A-00033656 con CAE válido sigue legal
(la cancelación de la orden no afecta al comprobante ya emitido), pero
la orden de origen tiene estado inconsistente. Reversible solo desde
la UI Contabilium si esa permite reactivar — sino queda así.

**Aplicación general:** este patrón (handler genérico con subpaths
decorativos) NO es exclusivo de Contabilium — es común en cualquier API
.NET MVC que no tenga rutas explícitas. Antes de confiar en un endpoint
no documentado, **el primer test es probar un nombre absurdo y ver si
responde igual**.

---

## 2026-05-13 — Reservas fantasma en Contabilium al facturar via API

**Bug del lado servidor de Contabilium**: al facturar una orden de venta
via `/api/comprobantes/crear` + `/emitirFE`, Contabilium **sí descuenta
`StockActual`** del depósito (correcto) PERO **NO libera el `StockReservado`**
de la orden (incorrecto). La orden queda en estado `Pendiente` para
siempre con su reserva colgada — aunque la mercadería ya salió.

Gabi reportó (2026-05-13) el síntoma: "Libres baja DOBLE — una vez por
menos físico, otra vez por reserva no liberada". Resultado operativo:
después de varias facturaciones via API, intentar facturar una orden
nueva con SKUs cuyo `StockConReservas` está agotado por reservas
fantasma → HTTP 500 `"El producto no tiene stock suficiente en el
inventario seleccionado"`.

**Fix definitivo** (sesión 2026-05-13): después de emitir la factura,
cancelar la orden (`POST /api/ordenesventa/Cancel?id=`). El Cancel
libera StockReservado sin tocar StockActual (que ya bajó solo). Ver
decisión completa en `_learning/decisions.md`.

**Cleanup históricas**: si encontrás el error `"stock no suficiente"` al
facturar masivo, correr
`_exploracion-api-contabilium/cleanup_reservas_fantasma.py` (DRY RUN
primero, después `--apply`). Lista órdenes Pendientes con factura
emitida vía API y las cancela en bulk.

---

## 2026-05-13 — Campo `ID` (D mayúscula) en `/api/ordenesventa/search`

`GET /api/ordenesventa/search` devuelve cada orden con campo **`ID`**
(D mayúscula), no `Id`. Lo descubrí cuando el primer dry run del cleanup
me dio 0 cruces con 109 órdenes + 109 RefExterna — todos los
`o.get("Id")` daban `None`.

Contra-intuitivo porque otros endpoints usan `Id` (minúscula): por
ejemplo `/api/comprobantes/search` devuelve `Id` para el ID del
comprobante. **No hay regla uniforme** entre endpoints.

**Defensa**: cuando cruces IDs entre endpoints distintos, hacer fallback:

```python
oid = str(o.get("ID") or o.get("Id") or "")
```

Aplicado en:
- `comisiones_data.py::cargar_ventas_desde_api` (filtro de excepción RefExterna)
- `_exploracion-api-contabilium/cleanup_reservas_fantasma.py`

---

## 2026-05-13 — `/api/inventarios/modificarStock` es ABSOLUTO, no relativo

El parámetro `cantidad` de `POST /api/inventarios/modificarStock?id=&idConcepto=&cantidad=N`
**sobreescribe `StockActual` al valor `N`**. No suma ni resta — setea.

Discovery validado (`discovery_modificar_stock.py`):
- StockActual baseline = 0, `cantidad=1` → StockActual = 1 (parece suma)
- StockActual = 1, `cantidad=-1` → StockActual = -1 (NO es "restar 1", es "setear a -1")
- StockActual = -1, `cantidad=1` → StockActual = 1 (confirmado: absoluto)

**Implicaciones**:
1. Para "descontar N" tenés que hacer `GET stock + calcular nuevo + POST cantidad=nuevo`. **Race condition** entre el GET y el POST.
2. NO afecta StockReservado (solo toca StockActual). Inútil para liberar reservas.

**Endpoint alternativo más seguro**: `POST /api/inventarios/movimientoInterno?idDepositoOrigen=&idDepositoDestino=&codigo=&cantidad=N`
es atómico y semánticamente más claro. Considerar antes que modificarStock
si necesitás ajustar inventario via API.

**Endpoints de inventario válidos** (para futuras consultas):
```
GET  /api/inventarios/getDepositos
GET  /api/inventarios/getStockByDeposito?id=&page=&pageSize=
GET  /api/inventarios/getStockBySKU?codigo=          ← útil
POST /api/inventarios/modificarStock?id=&idConcepto=&cantidad=N  ← ABSOLUTO, ojo
POST /api/inventarios/movimientoInterno?...           ← atómico, preferible
GET  /api/stock/Novedades?skip=&timestamp=
```

**NO existen** (probadas en sesión inicial y daban 404): `/api/depositos`,
`/api/stock` (a secas), `/api/inventario` (sin `s`). El prefix correcto
es **`/api/inventarios/`** (con `s` final).

---

## 2026-08-13 — Tres trampas de la API de cobranzas y dos de pandas

Encontradas armando el scoring crediticio (`credito_api.py` / `credito.py`).

### `/api/cobranzas/search` ignora la paginación

`page`, `pageSize` y `skip` devuelven **los mismos 50 primeros registros**
(orden descendente por fecha). `page=1` en particular tira un 404 con un error
interno de .NET ("Count must have a non-negative value"), mientras que `page=0`
y `page=2` devuelven lo mismo que sin parámetro. Probadas 11 variantes.

**Salida:** ventanear por **día**. Si un día tiene más de 50 recibos igual se
trunca; se detecta comparando contra `TotalItems`, que sí viene bien. Medido:
10 días truncados en 24 meses, ~99 recibos de 12.409 (0,8%). El reporte de
carga lo muestra en la app — nunca se toma la página corta como el total.

Sí funciona `filtro=<texto>` (matchea razón social), pero también topea en 50.

### `Pagos[]` del comprobante viene siempre vacío

La fecha de pago **no está** en la factura, ni en el header ni en el detalle.
Se probaron 40 comprobantes de un mes cerrado: `Pagos` vacío en todos. La
fecha de pago solo sale de `/api/cobranzas?id=`, que además trae contra qué
factura se imputa (`Detalle[].IDComprobante`, con `0` = pago a cuenta) y con
qué forma de pago se cobró.

Si se confía en `Pagos[]`, el score sale sin la variable más importante.

### `TotalPage` de `/api/comprobantes/search` no es la cantidad de páginas

Es el **tamaño de página** (50). Con `TotalItems=1097` devuelve
`TotalPage=50`. Paginar hasta `TotalPage` hace el doble de llamadas de las
necesarias; usarlo como cantidad de items deja meses incompletos. Paginar
hasta juntar `TotalItems` o hasta que una página no aporte nada nuevo.

### pandas: ponderar fechas por el epoch en nanosegundos DESBORDA

Calcular la fecha de pago ponderada por importe con
`(fechas.astype("int64") * importes).sum() / importes.sum()` desborda int64:
1,7e18 × 1e4 > 9,2e18. **No tira excepción** — devuelve fechas de 1965. El
síntoma fue un atraso promedio de **−20.324 días**, que por suerte era
absurdo a simple vista. Si el desborde hubiera sido chico, pasaba desapercibido.

**Fix:** ponderar sobre días desde una fecha ancla
(`(fecha - ANCLA).dt.total_seconds() / 86400`) y reconstruir el timestamp
después. Hay un test que lo blinda (`tests/test_credito.py`, caso 2).

### pandas: la columna toda vacía queda `object` y rompe la resta

Misma familia que la trampa ya conocida de `.abs()`. Cuando **ninguna**
factura tiene pago, la columna `fecha_pago_pond` queda toda NaN con dtype
`object`, y restarle un datetime tira `cannot subtract DatetimeArray from
ndarray[object]`. Lo mismo con las columnas de plata que quedan en NaN tras un
join vacío: `.round()` tira `loop of ufunc does not support argument 0 of type
float which has no callable rint method`.

**Fix:** coerción explícita (`pd.to_datetime(..., errors="coerce")` /
`pd.to_numeric(..., errors="coerce")`) después de todo join que pueda no
matchear. No es cosmético: es la diferencia entre andar y explotar.

### Contabilium: el `Saldo` de una NC viene POSITIVO, y lo sumábamos

`resumen_notas_credito` tomaba el campo `Saldo` de las notas de crédito tal
cual y `features_por_cliente` lo SUMABA a la exposición, con el comentario
"vienen negativos: se suman para netear". Es verdad para
`ImporteTotalNeto`, que viene negativo. **No es verdad para `Saldo`**: viene
positivo, porque es la *magnitud* del crédito sin aplicar. Peor: no es
consistente — de las 17 NC de SODIMAC, 16 traen el saldo positivo y una
negativa.

Efecto: un crédito **a favor** del cliente le inflaba la deuda. Sobre la
cartera entera, **$2,5M de exposición inventada** — DSO 85 en vez de 67, y
$7,2M de capital fuera de plazo en vez de $5,0M. 35 clientes estaban una
banda más abajo de lo que les correspondía.

**Fix:** normalizar a `-abs()` **fila por fila** antes de agrupar. Sobre la
suma no alcanza: la NC de signo invertido cancela a las otras. Blindado en
`tests/test_credito.py`, caso 10.

**Cómo se encontró:** Valeria revisó las cobranzas de SODIMAC a mano y dijo
que estaban al día; la app decía 153 días de DSO. El cruce factura por
factura contra el `Saldo` del ERP dio diferencia **cero**, así que la bajada
estaba bien y el error tenía que estar en el cálculo. Cuando alguien de la
operación contradice un número, cruzar contra la fuente cruda ANTES de
defenderlo.

### El bloque de facturas cobradas puede no existir

Si NINGÚN cliente tiene una factura cobrada, `f_pago` salía como
`pd.DataFrame()` vacío y desaparecían `facturas_cobradas`,
`plazo_pactado_max` y todas las de atraso. Después, `feat.get("plazo_pactado_max")`
devuelve `None`, `pd.to_numeric(None)` devuelve un **escalar** NaN, y
`.fillna()` sobre un escalar tira `AttributeError`. Con la cartera real no
pasa nunca; lo destapó un test con un solo cliente.

**Fix:** declarar siempre las columnas (`COLS_PAGO`) aunque el DataFrame
vaya vacío. Un DataFrame vacío sin columnas es una bomba de tiempo: el
KeyError aparece lejos del lugar donde se originó
(mismo espíritu que "errores que apuntan al lugar equivocado").

---

## 2026-09-09 — Tres trampas al exportar la facturación con detalle de items

Encontradas armando `_exploracion-api-contabilium/export_ventas_12m.py`
(12 meses, 10.805 comprobantes, 36.800 líneas de item).

### `NCTK` no está en `TIPOS_NEGATIVOS` y suma en vez de restar

`api_loader.TIPOS_NEGATIVOS` es `{"NCF", "NCT", "NCE"}` — los códigos de la
tabla de referencia de Contabilium. Pero la cuenta UY **no emite `NCT`: emite
`NCTK`** para la nota de crédito de eTicket. Los items de una NC vienen con
`Cantidad` y `PrecioUnitario` positivos, así que sin el signo manual una NCTK
**suma** como si fuera una venta.

Magnitud medida en 12 meses: 9 líneas, **$10.293**. Chico, pero el error es
estructural, no de escala.

**Defensa mejor que la lista de tipos:** el listado
`/api/comprobantes/search` ya trae `ImporteTotalNeto` **firmado** — negativo
para toda NC. Tomar el signo de ahí y dejar el set de tipos como respaldo
para el caso de un total en cero cubre cualquier tipo nuevo sin tener que
descubrirlo. Es lo que hace el export.

**Arreglado 2026-09-11** en `api_loader._signo_comprobante` y en
`rendicion._es_nota_credito`: las dos señales, y alcanza con una — el
`TipoFc` (ya con `NCTK` en ambas listas) **o** el total firmado. En rendición
el bug no era de monto sino de plata: una NC de eTicket pasaba por factura
cobrable y podía llegar a ejecutarse el cobro contra ella.
Blindado en `tests/test_signo_nota_credito.py` (12 casos, sin API).
Verificado contra agosto 2026: venta neta UYU $3.072.157,08, que cierra al
centavo con el header (FAC + TIK − NCF − NCTK).
`credito.TIPOS_NOTA_CREDITO` ya incluía `NCTK` (y `deudora` lo usa).
El mismo fix se aplicó en `gsu-contabilidad` (app de Contabilidad/COGS).

### `TipoDeCambio` viene poblado en las facturas en PESOS

El campo trae la cotización del dólar del día (38-40) **también cuando
`IDMoneda` es 794 (UYU)**. De 36.800 líneas, solo 10.491 tienen
`TipoDeCambio = 1.0`. **No es un factor de conversión**: multiplicar por él
para "pasar a pesos" multiplica por 40 el 71% de la facturación.

Solo se usa como cotización cuando la moneda NO es el peso. En 12 meses hubo
2 facturas en `IDMoneda = 796` (dólar, que tampoco está en
`api_loader.MONEDA_MAP` — salían como `MONEDA_796`): USD 12.523 de una
"MÁQUINA DE TENIS", ~$487.000 que sin convertir se contaban como si fueran
$12.523.

### `load_productos_api` filtra `Tipo == "Producto"` y deja los combos sin rubro

Cruzar los items facturados contra el maestro que devuelve
`load_productos_api` deja **11 SKU sin rubro ni sub_rubro**: son los combos
(`COM CDB`, `COM SLT`, `COM PZA`, …), que salen por `load_combos_api` y ese
DataFrame **no trae rubro** (solo sku, nombre, stock, precio).

Son 178 líneas y **$1,13M en 12 meses** que en un análisis por marca caían
en "sin clasificar". Para enriquecer facturación conviene armar el mapa
`sku → rubro/sub_rubro` directamente sobre `_fetch_all_conceptos`, sin
filtrar por `Tipo`.

### De yapa: el vendedor 231 no está en `VENDEDORES`

`vendedores.VENDEDORES` no lo tiene; vive aparte, en
`ID_VENDEDOR_TELEVENTAS = 231` (OP@SUPRABOND.COM.UY). Cualquier cruce que
use solo el dict lo muestra como `ID_231` — son 193 comprobantes en 12
meses, y **181 de ellos son las NC del 10% de descuento** que emite el
facturador. Es decir: el descuento comercial queda contablemente colgado de
televentas, no del vendedor que hizo la venta.

## 2026-10-09 — Un mensaje de error que manda a arreglar lo que no está roto

Valeria no podía conectarse a Contabilium en la app de Cobranzas: **HTTP
400** y el cartel *"Revisá el usuario y la contraseña de Contabilium"*.
Retipeó usuario y contraseña **varias veces** antes de avisar.

El cartel era mentira por construcción: `rendicion_web.login()` mapeaba
**todo** status distinto de 200 a ese mismo texto y **tiraba el cuerpo de
la respuesta**, que es el único dato que dice qué pasó. Tres causas muy
distintas — credenciales mal, bloqueo de red (Cloudflare), cambio del
contrato del endpoint — salían con la misma cara, y la única de las tres
que el usuario puede arreglar es la primera. Mismo patrón que el `except:
pass` que vuelve 3 causas un mensaje falso.

Ahora `login()` clasifica: 403/429/5xx o HTML en vez de JSON → `BloqueoRed`
("no es tu contraseña, avisale a Mariano"); 4xx con JSON → se muestra el
texto que devolvió Contabilium; 200 sin `jwt` → recién ahí
"usuario o contraseña incorrectos". Siempre con el `HTTP <code>` y los
primeros 300 caracteres de la **respuesta** (nunca del request: ahí va la
contraseña).

**Regla:** un mensaje de error que nombra una causa concreta tiene que
poder distinguirla de las otras. Si no puede, que diga qué contestó el
server y no adivine.

**Contexto que quedó pendiente:** desde el entorno de Claude
(IP de datacenter) **todos** los hosts de Contabilium — `app.`,
`internalapi.` y `rest.contabilium.com.uy` — responden 403 de Cloudflare,
así que el 400 de Valeria no se pudo reproducir. El `User-Agent` ya no
alcanza: es bloqueo por IP.

### Corolario: Streamlit Cloud corrió el script nuevo con el módulo viejo

Al desplegar el fix de arriba, la app murió con `AttributeError` en
`except rendicion_web.BloqueoRed`. El `rendicion_app.py` ya era el nuevo
(el traceback lo mostraba en la línea 254, que solo existe en la versión
nueva) pero `rendicion_web` seguía siendo el **cacheado**, sin la clase.
Pista para reconocerlo: el traceback muestra `login`, línea 79, y el
fragmento de código impreso **no corresponde** a esa función — Streamlit
lee el archivo NUEVO del disco para dibujar la línea, mientras el frame
viene del módulo VIEJO. Si el nombre de la función y el código impreso no
coinciden, es módulo cacheado, no un bug de lógica.

**Regla:** el script principal no debe referenciar un símbolo **nuevo** de
un módulo importado sin red (`getattr(mod, "Nuevo", ())` para un
`isinstance`, o atrapar la clase base). Y después de agregar símbolos a un
módulo, **Reboot app** desde Manage app: el push solo no garantiza el
reimport.

### 2026-10-13 — el error real, y por qué el diagnóstico va adentro de la app

Con el mensaje ya instrumentado apareció lo que contesta Contabilium:
`HTTP 400 {"code": "CONNECTION_EXCEPTION", "message": null}` — **y da lo
mismo con dos cuentas distintas** (Valeria y Mariano). O sea: no son las
credenciales, cambió algo del servicio. Que la respuesta sea **JSON de la
API** y no HTML de Cloudflare también prueba que Streamlit Cloud **no**
está bloqueado: el 403 en todos los hosts es solo de la IP del entorno de
desarrollo.

El problema para arreglarlo: las hipótesis (headers del navegador, host
`.com.uy`, `country` en mayúscula, path `/api/v3/`) **no se pueden probar
desde el entorno de desarrollo** — Cloudflare bloquea por IP — y pushear
una por vez cuesta un Reboot y una vuelta de días con quien usa la app.

**Patrón:** cuando el único lugar donde el código puede correr es
producción, el diagnóstico va **adentro de la app**, no en el código: un
botón que prueba las variantes de una corrida y dice cuál anda. La primera
variante tiene que ser **exactamente lo que hace el código hoy** (línea de
base) o no se puede saber si alguna mejora algo. Y que corte en la primera
que funciona, para no golpear de más un servicio de login.

### RESUELTO: Contabilium separó el login por país (2026-10-13)

**La causa:** el host genérico `internalapi.contabilium.com` pasó a ser el de
**Argentina**. Para `country=uy` devuelve `HTTP 400
{"code":"CONNECTION_EXCEPTION","message":null}`. El de Uruguay ahora es
**`internalapi.contabilium.com.uy`**. Un cambio de ellos, sin aviso.

**Cómo se encontró, y la lección:** no se pudo diagnosticar durante días
porque desde el entorno de desarrollo Cloudflare bloqueaba todos los hosts de
Contabilium. Se destrabó cuando Mariano prendió una **VPN de Uruguay** en su
máquina: la terminal sale por la red de Windows, así que de golpe se llegaba a
Contabilium y se pudo probar en vivo. **Con eso, 3 comandos bastaron** donde
una semana de hipótesis no había alcanzado:

1. Pegarle al login con **credenciales inventadas**: mismo
   `CONNECTION_EXCEPTION` ⇒ el endpoint ni mira las credenciales, el problema
   es el endpoint. (Un probe con credenciales falsas descarta media hipótesis
   sin arriesgar un bloqueo de cuenta.)
2. Bajar el **bundle JS de la pantalla de login**
   (`/v3/static/js/main.*.chunk.js`) y buscar los hosts: ahí estaban las
   constantes `REACT_APP_BASE` (ar), `REACT_APP_BASE_UY`, `_CL`, `_PY`. **El
   front de la propia app es la documentación que no existe.**
3. Probar el host nuevo con las credenciales inventadas:
   `{"code":"login_credentials","message":"Incorrect email or password."}` ⇒
   ese sí evalúa.

**Regla:** si una integración con un servicio multi-país deja de andar con un
error de conexión genérico, **sospechar del host antes que de las
credenciales**, y leer el front del proveedor para ver qué host usa hoy. El
país ya no viaja solo en el body: también está en el dominio.

**De yapa:** el bundle muestra que agregaron **MFA** al login
(`/v3/login/login-mfa`, `loginMfaInvalidCode`, …). Si algún día habilitan el
segundo factor en la cuenta que usa la app, el login automático se cae y no
hay forma de automatizarlo.


## 2026-11-20 — Los recibos con NC no le llegaban al cliente (la NC sí)

**Síntoma (Valeria, cliente de Mario):** al cliente le llega por mail la Nota
de Crédito del 10% pero no el recibo.

**Causa:** en el web de Contabilium el mail del recibo NO sale de `guardar`.
Lo dispara el navegador después (`/js/views/cobranzas.js`):
`guardar → generarPDF → (si hdnEnvioCR == "1") EnviarCobranzaAutomaticamente
{idCobranza, nombre: <pdf>}`. `rendicion_web.crear_recibo_con_nc` replicaba el
flujo hasta `guardar` y ahí cortaba: el recibo quedaba bien imputado pero
nunca se mandaba. La NC, creada por la API pública, sí sale sola.

**Fix:** `rendicion_web.enviar_recibo_por_mail` (mismo sessionId) +
`envio_automatico_activado` (lee `hdnEnvioCR`). Lo llama `rendicion_ejecutor`
SOLO después de verificar saldos en 0; si falla, `aviso_mail` y la cobranza
sigue OK (reenviar a mano, no re-ejecutar). Tests: `tests/test_rendicion_mail.py`.

**Sin verificar:** (1) que el mail realmente llegue — el endpoint contesta
`{"d": null}` aunque ande; lo confirma la primera cobranza con NC. (2) Si los
recibos de pago total (`/api/comprobantes/cobrar`, API pública) se mandan
solos: no se tocó ese camino. (3) Los recibos con NC hechos antes de hoy
nunca se mandaron.

**Lección:** al replicar un flujo del web, leer el JS de la pantalla, no solo
el HAR: los pasos que el navegador hace "después del OK" no se ven como parte
de la operación.

## 2026-12-04 — Login de Cobranzas: "usuario o contraseña incorrectos" con la contraseña buena
Contabilium cambió `/api/login`: con credenciales BUENAS contesta **200 `[]`** y deja la sesión en
cookies (la web llama con `credentials: "include"` y lee la cookie `CBL-Profile`). Con credenciales
malas sigue dando 400 `login_credentials`. La app buscaba `{"jwt"}` en el cuerpo y, sin él, decía
"contraseña incorrecta". Fix (8ffefdf): tomar todas las cookies del login, mantener el formato viejo
y verificar la sesión al conectar. **Probado solo con tests: falta el login real de Valeria.**

## 2026-12-04 — Facturación: la cola del depósito con 58 falsos pendientes y lentísima
El cruce de armados contra Contabilium miraba 90 días fijos (sin relación con el rango de fechas de
la pantalla). Los armados del 2-7/9 se cayeron de la ventana y aparecieron como "esperando factura";
cada uno dispara consultas propias, de ahí la lentitud. Fix (c47d448): la ventana arranca en el armado
pendiente más viejo − 30 días (piso 90, techo 365). Cola real: 303 armados → 3 pendientes de verdad.
