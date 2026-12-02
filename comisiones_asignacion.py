"""
comisiones_asignacion.py — Asignación manual de cobranzas "Sin asignar".

Una cobranza cuyo RUT no está en el maestro de clientes queda "Sin asignar" y
no comisiona (decisión 2026-11-02). Desde el 2026-12-02 se puede asignar a mano,
una por una, a un vendedor. Ver `_learning/decisions.md`.

Módulo aparte a propósito: `commissions.py` y `comisiones_data.py` están bajo
el invariante de comisiones y acá no hay fórmula. Lo que hace es mover filas
del balde `huerfanas_sin_asignar` al vendedor elegido; la comisión la vuelve a
calcular `commissions.compute_commissions`, así los tramos se aplican solos.

Clave de una asignación: el NÚMERO de la cobranza (no el RUT: el RUT de una
huérfana puede repetirse en varias cobranzas del mes, y el Sheet le come el
cero inicial).
"""

from __future__ import annotations

import copy

from commissions import SIN_ASIGNAR, VENDEDORES_EXCLUIDOS_OP

ASIGNACION_MANUAL = "manual"

# Tolerancia para decir que el importe guardado es "el mismo" que el de hoy.
_TOL_IMPORTE = 0.005


def vendedores_asignables(mapa_clientes: dict) -> list[str]:
    """Emails a los que se puede asignar una cobranza.

    Son las mismas claves que usa `por_vend` (vendedores con cartera en el
    maestro), sin las cuentas operativas. Ordenados para un selector estable.
    """
    return sorted(
        {
            str(v)
            for v in (mapa_clientes or {}).values()
            if v and str(v).upper() not in VENDEDORES_EXCLUIDOS_OP
            and str(v) != SIN_ASIGNAR
        }
    )


def _numeros_huerfanas(cobranzas: dict) -> list[str]:
    return [str(h[2]) for h in cobranzas.get("huerfanas_sin_asignar", [])]


def aplicar_asignaciones(
    cobranzas: dict,
    asignaciones: dict[str, str],
    vendedores_validos,
) -> dict:
    """Devuelve una COPIA de `cobranzas` con las asignaciones aplicadas.

    Args:
        cobranzas: dict de `comisiones_data.cargar_cobranzas_desde_api`.
        asignaciones: {numero_cobranza: email_vendedor}. Una entrada vacía o
            `SIN_ASIGNAR` se ignora (= dejarla sin asignar).
        vendedores_validos: emails permitidos (`vendedores_asignables`).

    La cobranza asignada sale de `huerfanas_sin_asignar` y entra a
    `por_vend[v]` y `detalle[v]` con `asignacion="manual"`. No muta la
    entrada (vive cacheada y en session_state: mutarla sumaría dos veces).

    Raises:
        ValueError: vendedor fuera de `vendedores_validos`, número que no es
            una cobranza Sin asignar del período, o número repetido entre las
            huérfanas (no se sabría a cuál se refiere).
    """
    validos = set(vendedores_validos)
    pedidas = {
        str(n): str(v)
        for n, v in (asignaciones or {}).items()
        if v and str(v) != SIN_ASIGNAR
    }
    out = copy.deepcopy(cobranzas)
    if not pedidas:
        return out

    numeros = _numeros_huerfanas(cobranzas)
    repetidos = {n for n in numeros if numeros.count(n) > 1}
    for n, v in pedidas.items():
        if v not in validos:
            raise ValueError(
                f"Vendedor '{v}' no es asignable (no tiene cartera o es una "
                f"cuenta operativa)."
            )
        if n not in numeros:
            raise ValueError(
                f"La cobranza {n} no está entre las Sin asignar del período."
            )
        if n in repetidos:
            raise ValueError(
                f"El número de cobranza {n} aparece más de una vez entre las "
                f"Sin asignar; no se puede asignar a mano."
            )

    por_vend = dict(out.get("por_vend", {}))
    detalle = {v: list(f) for v, f in out.get("detalle", {}).items()}
    quedan = []
    for rut, razon, nro, imp, fecha in out.get("huerfanas_sin_asignar", []):
        v = pedidas.get(str(nro))
        if v is None:
            quedan.append((rut, razon, nro, imp, fecha))
            continue
        por_vend[v] = por_vend.get(v, 0.0) + float(imp)
        detalle.setdefault(v, []).append({
            "codigo": rut,
            "razon": razon,
            "numero": nro,
            "fecha": fecha,
            "importe": float(imp),
            "asignacion": ASIGNACION_MANUAL,
        })
    out["por_vend"] = por_vend
    out["detalle"] = detalle
    out["huerfanas_sin_asignar"] = quedan
    return out


def asignaciones_aplicadas(cobranzas_eff: dict) -> list[dict]:
    """Filas asignadas a mano en un dict ya aplicado (para mostrar y guardar)."""
    filas = []
    for v, lista in cobranzas_eff.get("detalle", {}).items():
        for c in lista:
            if c.get("asignacion") == ASIGNACION_MANUAL:
                filas.append({
                    "numero": str(c.get("numero", "")),
                    "vendedor": v,
                    "rut_cliente": str(c.get("codigo", "")),
                    "razon_social": str(c.get("razon", "") or ""),
                    "fecha_cobranza": str(c.get("fecha", "") or ""),
                    "importe": float(c.get("importe", 0.0)),
                })
    return sorted(filas, key=lambda f: f["numero"])


def conciliar_guardadas(
    cobranzas: dict,
    guardadas: list[dict],
    vendedores_validos,
) -> tuple[dict[str, str], list[dict]]:
    """Cruza las asignaciones guardadas contra las Sin asignar de hoy.

    Solo se re-aplica una asignación si la cobranza sigue Sin asignar, con el
    mismo importe, y el vendedor sigue siendo asignable. Lo demás vuelve como
    problema para mostrarlo, nunca se aplica en silencio.

    Returns:
        (asignaciones {numero: vendedor}, problemas [{numero, vendedor,
        importe_guardado, motivo}])
    """
    validos = set(vendedores_validos)
    hoy = {}
    numeros = _numeros_huerfanas(cobranzas)
    for rut, razon, nro, imp, fecha in cobranzas.get("huerfanas_sin_asignar", []):
        hoy[str(nro)] = float(imp)

    ok: dict[str, str] = {}
    problemas: list[dict] = []
    for g in guardadas or []:
        n = str(g.get("numero", "")).strip()
        v = str(g.get("vendedor", "")).strip()
        try:
            imp_g = float(g.get("importe", 0.0) or 0.0)
        except (TypeError, ValueError):
            imp_g = float("nan")
        motivo = None
        if not n or not v:
            motivo = "fila incompleta"
        elif n not in hoy:
            motivo = (
                "ya no figura como Sin asignar (anulada, o el cliente ya está "
                "en el maestro y comisiona solo)"
            )
        elif numeros.count(n) > 1:
            motivo = "número repetido entre las Sin asignar"
        elif not abs(hoy[n] - imp_g) < _TOL_IMPORTE:
            motivo = f"cambió el importe (hoy {hoy[n]:,.2f})"
        elif v not in validos:
            motivo = "el vendedor ya no es asignable"
        if motivo:
            problemas.append({
                "numero": n, "vendedor": v, "importe_guardado": imp_g,
                "motivo": motivo,
            })
        else:
            ok[n] = v
    return ok, problemas
