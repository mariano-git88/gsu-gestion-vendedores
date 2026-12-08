"""Control: ¿toda factura del período quedó contada en comisiones?

Uso (desde la carpeta del repo):
    .venv/bin/python scripts/control_comisiones_vs_facturas.py 2026-12-01 2026-12-31

Nació con la opción C (facturarOV, 2026-12-07): las facturas de facturarOV
dejan la orden Finalizada y SIN RefExterna, las del camino crear la dejan
Cancelada CON RefExterna. Comisiones cuenta órdenes, no facturas. Este control
cruza cada FAC emitida con su orden y la clasifica. Lo esperado:
  - "OK contada" casi todo;
  - "NO contada (vendedor OP / sin clientes)" = reglas de comisiones, normal;
  - "orden de un mes anterior" = se cuenta en el mes en que se creó la orden;
  - "sin orden" = factura hecha a mano en la web sin orden (revisar a ojo);
  - "NO contada (??)" o "duplicadas" ≠ vacío → PROBLEMA, mirar antes de pagar.
Correr desde la raíz del repo (usa .streamlit/secrets.toml).
"""
import sys, json, tomllib; sys.path.insert(0,'.')
from collections import Counter, defaultdict
import api_loader, comisiones_data as cd
d,h = sys.argv[1], sys.argv[2]
sec=tomllib.load(open('.streamlit/secrets.toml','rb'))
s=api_loader.obtener_token(sec['contabilium_client_id'],sec['contabilium_client_secret'])
s,mapa,vv=cd.cargar_clientes_para_comisiones(s)
s,ids=cd.cargar_ids_ordenes_facturadas_via_api(s,d,h)
s,v=cd.cargar_ventas_desde_api(s,d,h,vv,ids_facturadas_via_api=ids)
contadas={f["numero"]:(vend,f) for vend,fs in v["detalle"].items() for f in fs}
dup=[n for n,c in Counter(f["numero"] for fs in v["detalle"].values() for f in fs).items() if c>1]
import datetime as dt
d0=(dt.date.fromisoformat(d)-dt.timedelta(days=90)).isoformat()
s,ords=api_loader.api_paginate(s,f"/api/ordenesventa/search?fechaDesde={d0}&fechaHasta={h}")
por_idcomp={int(o["IDComprobante"]):o for o in ords if (o.get("IDComprobante") or 0)>0}
por_id={str(o["ID"]):o for o in ords}
s,comps=api_loader.api_paginate(s,f"/api/comprobantes/search?fechaDesde={d}&fechaHasta={h}")
res=Counter(); prob=[]
def _antes(o, d):
    f=str(o.get("FechaCreacion") or "")
    try: iso=cd._parse_fecha_uy_a_iso(f)
    except Exception: return False
    return bool(iso) and iso[:10] < d
for c in comps:
    num=str(c.get("Numero") or "")
    if c.get("TipoFc")!="FAC" or num.endswith("-00000000"): res[f"no-FAC ({c.get('TipoFc')}) o borrador"]+=1; continue
    num="FAC "+num
    o = por_idcomp.get(int(c.get("ID") or c.get("Id") or 0)) or por_id.get(str(c.get("RefExterna") or "").strip())
    if o is None: res["FAC sin orden del período"]+=1; prob.append(("sin orden", num, c.get("RazonSocial") or c.get("Cliente"), c.get("ImporteTotalNeto") or c.get("Total"))); continue
    via = "facturarOV/web" if (o.get("IDComprobante") or 0)>0 else "crear(RefExterna)"
    n=o["NumeroOrden"]
    if n not in contadas and str(o.get("FechaCreacion",""))[:10] and _antes(o, d): res[f"FAC de orden de un mes anterior · {via}"]+=1; continue
    if n in contadas: res[f"OK contada · {via}"]+=1
    else:
        motivo = "vendedor OP" if o["Vendedor"].strip() in cd.VENDEDORES_EXCLUIDOS_OP else ("vendedor sin clientes" if o["Vendedor"].strip() not in vv else "??")
        res[f"FAC con orden NO contada ({motivo})"]+=1
        if motivo=="??": prob.append(("NO contada", num, n, o["Estado"], o["Vendedor"]))
print("Período", d, "a", h, "| órdenes contadas:", len(contadas), "| duplicadas:", dup)
for k,c in sorted(res.items()): print(f"  {c:4d}  {k}")
print("excluidas por comisiones:", v["excluidas"])
for p in prob[:40]: print("  !", p)
