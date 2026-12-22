# Venta en caliente con e-Remito firmado — diseño

Fecha: 2026-12-16 · Pedido por: Mariano · Usuarios: vendedores (celular), Dayana (carga del auto), Valeria/oficina (facturación) · Validado en el circuito por Ernesto y Valeria (mail 15–16/12).

## 1. Qué es y por qué

GSU incorpora la venta "en caliente": el vendedor sale del depósito con mercadería en su auto, la vende y la entrega en el momento al cliente. Hace falta:

- **Respaldo de la entrega:** el cliente firma, con el dedo en el celular del vendedor, el **e-Remito oficial de Contabilium** (CFE ante DGI; decisión de Mariano, no sirve un comprobante propio).
- **Stock en orden:** saber qué tiene cada vendedor arriba del auto y que no se venda lo que no hay.
- **Facturación ordenada:** la oficina factura después (cuando el vendedor rinde o al día siguiente), sabiendo qué factura salió de qué remito.
- **Control de reposición (pedido de Mariano):** cuando un vendedor pide más unidades de un SKU que se le terminó, Dayana tiene que poder controlar que se facturaron todas las unidades que tenía asignadas.

Éxito = un vendedor entrega, el cliente firma en el celular, y la oficina factura sin tipear nada, con el stock de cada vendedor cuadrando unidad por unidad.

## 2. Hechos verificados (base del diseño)

| Hecho | Cómo se sabe |
|---|---|
| La API pública de Contabilium no tiene remitos (ni endpoint ni tipo de comprobante). | Manual de 50 págs. y colección Postman sin menciones; `comprobantes/search` jun–dic 2026: solo FAC/NCF/TIK/NCTK. |
| La pantalla web de remitos usa una API interna con sesión: `POST /api/remitos/GuardarRemito`, `POST /api/remitos/GenerarFile?idRemito=`, `GET /api/remitos/ObtenerRemito?idRemito=`, `POST /api/remitos/ObtenerRemitos`, `GET /api/remitos/ObtenerNumeroRemito?idPuntoDeVenta=`, descarga `GET /pdfGenerator.ashx?file=<archivo>&tipoDeArchivo=remito`. | Código JS de la pantalla (`/App/Servicios/servicioRemitos.js`, `/App/Controllers/Remitos/remitose.js`), leído 15/12. **No probado desde afuera.** |
| Body de GuardarRemito: `idRemito:0, idPersona, idDomicilio, fecha (dd/MM/yyyy), numero, condicionVenta, tipoGuia (obligatorio fuera de AR), idPuntoDeVenta, transporte, cargarDatosTransporte, datosTransporte{…}, observaciones, tipoDeCambio, items[{numero, idConcepto, codigoConcepto, nombre, cantidad, idMoneda, precioUnitario}]`. No tiene depósito. | `remitose.js` (`inicializarRemito`, `guardarRemito`, `agregarItemArray`). Valores válidos de `tipoGuia` en UY: **desconocidos**. |
| El e-Remito **no mueve stock**. | Day, al emitir los de prueba (mail de Valeria 15/12). |
| Un e-Remito emitido **no se puede eliminar ni editar** desde Contabilium. | Valeria 15/12 (existe `EliminarRemito` en el JS, pero la pantalla no lo deja para los emitidos). |
| Contabilium **no tiene "facturar desde remito"**; solo lo inverso (`GenerarRemitoDesdeComprobante`). | `servicioRemitos.js`; `js/views/comprobantes.js` no menciona remitos. |
| Punto de venta para venta en caliente: **Ruta 101**. | Mariano 15/12. (Day emitió uno con Paysandú 816: el PDV importa.) |
| Hay dos e-Remitos de prueba emitidos (REM A-0000001 a CRAFTERS UY SAS, PDV Paysandú 816; otro con Ruta 101). | Mail de Valeria; HAR `Assets - Claude + GSU/remito.har`. Cómo se anulan ante DGI: **pendiente con el contador**. |
| `facturarOV` no acepta parámetros (ni depósito, ni fecha, ni condición). En las pruebas descontó de VENTAS (832); la app solo lo usa si inventario = 832 y condición = "30 cuenta corriente". | `facturador.py:1080-1130`, pruebas 3/12 y 8/12. Si respeta el depósito de la orden: **no probado**. |
| El camino de siempre (`crear` + `emitirFE` + cancelar orden) acepta depósito (`IDInventario`), fecha y condición. | `facturador.py`, en producción. |
| Movimiento entre depósitos por API: `/api/inventarios/movimientoInterno`. `modificarStock` es **absoluto** (pisa): no usarlo para esto. | Postman; memoria del proyecto. |
| Las órdenes que crea la app de pedidos llevan `IDVendedor` = vendedor de cartera del cliente (`IdUsuarioAdicional`) e `IDInventario` elegible. | `pedidos_orden.py:23-26, 266-267`. |
| Login web por usuario/contraseña ya replicado (cookies de sesión). | `rendicion_web.login`. |

## 3. Metas, no-metas, anti-metas

**Metas**
1. El vendedor emite el e-Remito desde el celular y el cliente lo firma ahí mismo.
2. Stock por vendedor: depósito propio en Contabilium, carga y devolución registradas por Dayana.
3. La venta reserva stock del depósito del vendedor (orden de venta) y la oficina la factura con un toque.
4. Vínculo visible remito ↔ orden ↔ factura.
5. Control de Dayana antes de reponer: todo lo asignado está vendido-y-facturado, devuelto o en el auto.
6. Alerta diaria a la oficina con lo firmado sin facturar.

**No-metas**
- Imprimir remitos (no hay impresora; todo digital).
- Cobrar en el momento (la cobranza sigue por Rendición).
- Cambiar precios en la calle.

**Anti-metas (falla aunque "ande")**
- **Un e-Remito duplicado** por un reintento: no se puede borrar y es un documento fiscal. Nunca reemitir a ciegas.
- **Un remito emitido sin orden** (o una orden sin remito) que nadie ve.
- **Stock del vendedor que no cuadra** sin que salte en el control de Dayana.
- Que el vendedor pueda entrar a Contabilium por su cuenta.
- Mostrar "listo" cuando algo quedó en estado desconocido.

## 4. Enfoques considerados

- **A. Remito + orden de venta (elegido por Mariano, 15/12).** Al confirmar la entrega se emite el e-Remito y se crea una orden con los mismos ítems y el número de remito. La orden reserva stock y la oficina factura con un toque. Ventaja: reutiliza el circuito de facturación en producción y deja el vínculo armado.
- **B. Depósito "REMITOS" y facturar armando la factura de cero.** Descartado: más movimientos, factura manual, sin vínculo.
- **A + depósito por vendedor (versión final, 16/12).** A con un depósito por vendedor como origen de la orden. Resuelve la pregunta de Valeria (dónde está la mercadería), la de Ernesto (que el vendedor vea solo lo que lleva) y el control de reposición. Costo: Dayana registra carga y devolución.

## 5. El diseño

### 5.1 Roles y acceso
- **Vendedor:** entra a la app con su usuario y clave **de la app**. No conoce la contraseña de Contabilium.
- **Un solo usuario de Contabilium para la herramienta** (Mariano, 17-18/12; reemplaza "uno por vendedor"): exclusivo si el plan lo permite sin costo; si no, **op@ (231)**, sujeto a que la primera prueba confirme que dos sesiones simultáneas del mismo usuario no se desconectan. Usuario y contraseña en los secrets de la app; sin verificación en dos pasos. El nombre del vendedor va en las observaciones del remito (sale en el PDF) y en `vc_remitos`. Emisión serializada (de a un remito por vez). Si es op@: acordar que nadie cambie la contraseña sin avisar.
- **Dayana:** pantalla de carga/devolución y control.
- **Oficina (Valeria):** cola de facturación y alertas.
- La orden y la factura se crean con la API (credenciales de siempre), con `IDVendedor` = vendedor de cartera del cliente, igual que la app de pedidos.
- **Cada vendedor solo vende a su propia cartera** (Mariano, 17/12, opción c): la búsqueda del paso 1 muestra únicamente clientes con `IdUsuarioAdicional` = ese vendedor. Así vendedor de la orden = quien vendió = cartera, sin ambigüedad de comisión.

### 5.2 Stock: un depósito por vendedor
- Un depósito por vendedor en Contabilium (ej. "AUTO MARIO"), creado a mano en el panel. Mapeo vendedor → ID de depósito en código, como `vendedores.py`.
- **Carga (Dayana):** elige vendedor, SKU y cantidades → `movimientoInterno` VENTAS → depósito del vendedor. Se verifica releyendo el stock de ambos depósitos.
- **Devolución (Dayana):** depósito del vendedor → VENTAS, igual.
- Cada carga y devolución queda en un log (Google Sheet, tab propia).

### 5.3 Venta en el celular (vendedor)
1. Elige el cliente de **su cartera** (búsqueda por nombre/RUT). Se muestran domicilio y condición de venta de la ficha. Si no existe, **alta de cliente** (5.3.1).
2. Ve **solo lo que tiene en su depósito**, con el disponible (físico − reservado). No puede pasarse del disponible.
3. Carga cantidades. Precios de la lista del cliente, sin edición.
4. Resumen: cliente, domicilio, condición de venta, ítems, total. Aviso: "El e-Remito no se puede editar ni eliminar después".
5. **Emitir:**
   a. Se escribe primero un registro "emitiendo" con un ID propio (para no duplicar).
   b. `GuardarRemito` con PDV Ruta 101, `condicionVenta` de la ficha y observaciones con el ID propio.
   c. Se verifica releyendo (`ObtenerRemito`/`ObtenerRemitos`), no por el status HTTP.
   d. `GenerarFile` y descarga del PDF.
   e. Se crea la orden de venta: depósito del vendedor, mismos ítems y precios, número de remito en observaciones.
   f. Si cualquier paso queda en estado desconocido, el registro queda **"a revisar"** y se resuelve releyendo. **Nunca se reemite solo.**
6. **Firma:** pantalla para el cliente con el remito (ítems, cantidades, condición de venta), nombre, aclaración/documento y firma con el dedo.
7. Se estampa la firma (con nombre, aclaración, fecha y hora) en el PDF del e-Remito. Se guarda y se manda por mail al cliente.

**5.3.1 Alta de cliente desde el celular** (Mariano, 17/12: permitido para venta en caliente)
- Datos: tipo y número de documento (RUT o CI), razón social, nombre de fantasía, domicilio, departamento, ciudad/CP, teléfono, mail (obligatorio: ahí va el remito firmado).
- Antes de crear: buscar por documento (`GetClientByDoc`) para no duplicar; si existe en la cartera de otro vendedor, no se crea y se avisa (la venta no se puede hacer: regla de cartera).
- Se crea con `televentas_cliente.crear_cliente()` (ya en producción) con `IdUsuarioAdicional` = el vendedor que lo da de alta.
- `CreateCliente` no fija lista de precios ni condición de venta: el cliente nuevo queda con los defaults de Contabilium. *Llamada mía:* se vende con esos defaults y el cliente aparece marcado "nuevo" en la cola de la oficina y en la alerta diaria para que la oficina revise ficha, lista y condición.
- A verificar en la prueba: que el cliente creado por API tenga un domicilio utilizable como `idDomicilio` del remito.

**5.3.2 Cliente que no firma o rechaza después de emitido** (Mariano, 17/12: OK)
- El remito queda **"sin firma"** y va a la oficina como **"a revisar"**, con el motivo que cargue el vendedor.
- La orden sigue reservando el stock del depósito del vendedor hasta que la oficina decida: facturar igual, o cancelar la orden (libera la reserva) y anular el remito según indique el contador.
- El control de Dayana cuenta esas unidades como "pendiente de facturar" hasta que se resuelvan.

**Recuperación:** emitir y firmar son pasos separados. Una recarga del celular, falta de señal o un cliente ausente deja el remito **"pendiente de firma"** en una lista del vendedor, y se retoma sin volver a emitirlo.

### 5.4 Oficina
- Lista "entregas firmadas sin facturar": remito, firma, orden, vendedor, fecha.
- Facturar una o todas. El depósito es el del vendedor, así que va por el camino `crear` + `emitirFE` + cancelar orden, salvo que se pruebe que `facturarOV` respeta el depósito.
- Fecha: por defecto la de hoy (vencimiento desde la facturación). Opción por lote de facturar con la fecha de cada remito.
- La factura lleva el número de remito en observaciones.
- Alerta diaria por mail con lo firmado sin facturar y lo que esté "a revisar" o "pendiente de firma" hace más de 1 día.

### 5.5 Control de Dayana (reposición)
Por vendedor y SKU, en una tabla:

| cargado | devuelto | vendido (remitos) | facturado | pendiente de facturar | en el auto (Contabilium) | diferencia |
|---|---|---|---|---|---|---|

- "En el auto" = stock **físico** del depósito del vendedor en Contabilium. Lo vendido sin facturar sigue físicamente ahí (reservado por la orden) hasta que se factura.
- Cuadre: `diferencia = cargado − devuelto − facturado − físico`. Tiene que dar 0; si no, rojo. (No restar "vendido": lo vendido sin facturar ya está dentro de físico.)
- Columna aparte, informativa: `pendiente de facturar = vendido − facturado` (= reservado del depósito).
- Al cargar más de un SKU, la pantalla muestra primero esa fila. Avisa si pendiente de facturar > 0 o diferencia ≠ 0, y pide confirmación explícita para cargar igual.

### 5.6 Datos
Google Sheet existente del proyecto (patrón de `gsheets.py`: append reintentable sin duplicar):
- `vc_movimientos`: carga/devolución (fecha, vendedor, SKU, cantidad, quién, resultado verificado).
- **Una factura por remito** (1:1). *Llamada mía:* hace directo el vínculo remito ↔ factura y "facturar todas" es un lote de facturas individuales.
- `vc_remitos`: ID propio, estado (`emitiendo` / `a revisar` / `pendiente de firma` / `sin firma` / `firmado` / `facturado` / `cancelado`), vendedor, cliente, ID y número de remito, ID de orden, ID de factura, dónde está el PDF firmado, nombre y aclaración del firmante, fechas.

### 5.7 Stock en los autos y el resto de los cálculos
*Llamada mía:* hoy todo lee VENTAS + MFLEX (`api_loader.DEPOSITOS_INVENTARIO`). Lo que está en los autos sigue siendo de la empresa: se **suma** a los cálculos de stock total, quiebre y compras. **No** se suma al disponible que usa la carga de pedidos (no se puede prometer a otro cliente lo que va en un auto).

### 5.8 Login de la app
`auth.py` hoy usa una contraseña compartida. La app necesita saber qué vendedor entra (para su depósito y su usuario de Contabilium): login por vendedor, con clave propia en secrets.

## 6. Decisiones a registrar en `_learning/decisions.md` (antes de implementar)
1. Remitos por API interna con sesión web de usuarios dedicados (la pública no los tiene).
2. Opción A + depósito por vendedor; la orden sale del depósito del vendedor.
3. `IDVendedor` de la orden = vendedor de cartera; cada vendedor solo vende a su cartera; el alta de cliente lo asigna a quien lo da de alta.
4. Anti-duplicado del e-Remito: registro previo + verificación por relectura; nunca reemitir automáticamente.

## 7. Lo que queda al constructor
- Dónde vive (página nueva en Streamlit, app nueva o dentro de una existente, respetando el límite de apps de Streamlit Cloud).
- Componente de firma táctil. **Primero un spike en un Android real** (Android recarga al cambiar de app).
- Almacenamiento del PDF firmado. Ojo: las service accounts no tienen cuota en Drive personal. Hay que verificar la opción antes de elegirla.
- Canal del mail al cliente y de la alerta diaria. Ver qué existe en el repo antes de sumar uno nuevo.
- Cómo se resuelven los precios por lista (reutilizar `listas.py` y lo que use pedidos).
- Tests, siguiendo `tests/`. Estampado de firma con la librería de PDF que ya esté en el proyecto si alcanza.

## 8. Pruebas en real antes de dar por hecho (cada una con OK de Mariano)
1. Login web con un usuario dedicado + `GuardarRemito` + `GenerarFile` + PDF desde afuera, con un caso real chico. Confirmar `tipoGuia` válido y que `condicionVenta` se imprime.
2. Crear un depósito de vendedor + `movimientoInterno` ida y vuelta, verificado releyendo.
3. Orden desde el depósito del vendedor → facturar → confirmar que descuenta de ese depósito y libera la reserva. Probar también `facturarOV` para ver si respeta el depósito.
4. Firma en Android real con recarga en el medio.

## 9. Pendientes fuera del código
- Anulación de los e-Remitos de prueba: consultar al contador.
- Usuario para la herramienta: confirmar si el plan trae uno libre; si no, op@ + prueba de sesiones simultáneas (primera prueba de la sección 8).
- Crear los depósitos por vendedor en Contabilium.
