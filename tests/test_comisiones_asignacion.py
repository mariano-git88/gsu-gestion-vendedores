"""
test_comisiones_asignacion.py — Asignación manual de cobranzas "Sin asignar".

Datos 100% sintéticos (repo público). Corre con pytest o directo:
    python3 tests/test_comisiones_asignacion.py
"""

import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import comisiones_ajuste as A
import comisiones_asignacion as M
import commissions as C

V1 = "VEND1@EJEMPLO.UY"
V2 = "VEND2@EJEMPLO.UY"
OP = "OPDAYANA@SUPRABOND.COM.UY"


def _cobranzas():
    return {
        "por_vend": {V1: 650_000.0, V2: 800_000.0},
        "detalle": {
            V1: [{"codigo": "111", "razon": "Cli A", "numero": "0001-1",
                  "fecha": "2026-11-02", "importe": 650_000.0,
                  "asignacion": "directa"}],
            V2: [{"codigo": "222", "razon": "Cli B", "numero": "0001-2",
                  "fecha": "2026-11-03", "importe": 800_000.0,
                  "asignacion": "directa"}],
        },
        "huerfanas_sin_asignar": [
            ("0999", "Huérfano X", "0002-10", 100_000.0, "2026-11-07"),
            ("0999", "Huérfano X", "0002-11", 5_000.0, "2026-11-14"),
            ("0888", "Huérfano Y", "0002-12", 30_000.0, "2026-11-20"),
        ],
        "descartadas_sin_vendedor": [("333", "Sin vend", "0003-1", 1_000.0)],
        "monedas_no_uyu": [],
    }


def _ventas():
    return {"netas": {V1: 0.0, V2: 0.0}, "brutas": {V1: 0.0, V2: 0.0}}


def test_asignables_sin_op_ni_vacios():
    mapa = {"1": V2, "2": V1, "3": None, "4": OP, "5": V1}
    assert M.vendedores_asignables(mapa) == [V1, V2]


def test_sin_asignaciones_es_identico_y_copia():
    cob = _cobranzas()
    out = M.aplicar_asignaciones(cob, {}, [V1, V2])
    assert out == cob and out is not cob
    out2 = M.aplicar_asignaciones(cob, {"0002-10": C.SIN_ASIGNAR}, [V1, V2])
    assert out2 == cob


def test_mueve_la_cobranza_y_no_muta_la_entrada():
    cob = _cobranzas()
    antes = copy.deepcopy(cob)
    out = M.aplicar_asignaciones(cob, {"0002-10": V1}, [V1, V2])
    assert cob == antes  # entrada intacta (vive cacheada)
    assert out["por_vend"][V1] == 750_000.0
    assert out["por_vend"][V2] == 800_000.0
    nums = [h[2] for h in out["huerfanas_sin_asignar"]]
    assert nums == ["0002-11", "0002-12"]
    fila = [d for d in out["detalle"][V1] if d["numero"] == "0002-10"][0]
    assert fila["asignacion"] == M.ASIGNACION_MANUAL
    assert fila["importe"] == 100_000.0
    # aplicar dos veces sobre el original no acumula
    out_b = M.aplicar_asignaciones(cob, {"0002-10": V1}, [V1, V2])
    assert out_b["por_vend"][V1] == 750_000.0


def test_total_se_conserva_y_persistir_sin_numeros_repetidos():
    cob = _cobranzas()
    out = M.aplicar_asignaciones(cob, {"0002-10": V1, "0002-12": V2}, [V1, V2])
    tot = lambda c: (sum(c["por_vend"].values())
                     + sum(h[3] for h in c["huerfanas_sin_asignar"]))
    assert abs(tot(out) - tot(cob)) < 1e-9
    filas = A.cobranzas_para_persistir(out)
    nums = [f["numero"] for f in filas]
    assert len(nums) == len(set(nums)) == 6
    por_num = {f["numero"]: f["vendedor"] for f in filas}
    assert por_num["0002-10"] == V1
    assert por_num["0002-12"] == V2
    assert por_num["0002-11"] == ""


def test_recalculo_mueve_solo_al_vendedor_asignado_por_tramos():
    cob = _cobranzas()
    ventas = _ventas()
    base = {r["vendedor"]: r for r in C.compute_commissions(ventas, cob)}
    out = M.aplicar_asignaciones(cob, {"0002-10": V1}, [V1, V2])
    nuevo = {r["vendedor"]: r for r in C.compute_commissions(ventas, out)}
    assert set(nuevo) == set(base)  # no aparece ninguna fila nueva
    assert nuevo[V2] == base[V2]
    # 650k → 750k: comisiona solo lo que pasa los 700k (50k × 3% = 1.500)
    esperado = C.comision_cobranza(750_000) - C.comision_cobranza(650_000)
    assert abs(esperado - 1_500) < 1e-6
    assert abs(nuevo[V1]["comision_cobranza"]
               - base[V1]["comision_cobranza"] - esperado) < 1e-6


def test_rechaza_vendedor_invalido_y_numero_ajeno():
    cob = _cobranzas()
    for asig in ({"0002-10": OP}, {"0002-10": "Sin asignar x"},
                 {"0001-1": V1}, {"no-existe": V1}):
        try:
            M.aplicar_asignaciones(cob, asig, [V1, V2])
        except ValueError:
            continue
        raise AssertionError(f"debía rechazar {asig}")


def test_rechaza_numero_repetido_entre_huerfanas():
    cob = _cobranzas()
    cob["huerfanas_sin_asignar"].append(
        ("0777", "Otro", "0002-10", 1.0, "2026-11-30"))
    try:
        M.aplicar_asignaciones(cob, {"0002-10": V1}, [V1, V2])
    except ValueError:
        return
    raise AssertionError("debía rechazar número repetido")


def test_asignaciones_aplicadas_lista_solo_las_manuales():
    out = M.aplicar_asignaciones(_cobranzas(), {"0002-12": V2}, [V1, V2])
    filas = M.asignaciones_aplicadas(out)
    assert [(f["numero"], f["vendedor"], f["importe"]) for f in filas] == [
        ("0002-12", V2, 30_000.0)]
    assert filas[0]["rut_cliente"] == "0888"


def test_conciliar_guardadas():
    cob = _cobranzas()
    guardadas = [
        {"numero": "0002-10", "vendedor": V1, "importe": 100_000.0},  # ok
        {"numero": "0002-11", "vendedor": V2, "importe": 4_000.0},    # importe
        {"numero": "0002-99", "vendedor": V1, "importe": 1.0},        # no está
        {"numero": "0002-12", "vendedor": OP, "importe": 30_000.0},   # vendedor
    ]
    ok, probl = M.conciliar_guardadas(cob, guardadas, [V1, V2])
    assert ok == {"0002-10": V1}
    assert sorted(p["numero"] for p in probl) == ["0002-11", "0002-12", "0002-99"]


if __name__ == "__main__":
    fallos = 0
    for nombre, fn in list(globals().items()):
        if nombre.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  [OK] {nombre}")
            except AssertionError as e:
                fallos += 1
                print(f"  [FALLA] {nombre}: {e}")
    print("TODO OK" if not fallos else f"{fallos} FALLA(S)")
    sys.exit(1 if fallos else 0)
