"""Las cuentas del consejero (app/consejo.py): aritmética sobre datos inventados.

Nada de Claude aquí: son las funciones que calculan. Las fechas son fijas (todas las funciones
aceptan `today`), así que el resultado no depende del día en que se ejecuten los tests.
"""
from datetime import date

import pytest

from app import consejo, db, repo

HOY = date(2026, 6, 15)          # con día de cobro 28: periodo del 28 de mayo al 27 de junio
_n = iter(range(1, 10 ** 6))


def banco(cuenta, cents, descripcion, dia, raw, categoria=None, code="", auto=None):
    """Un gasto como los que trae el banco (external_id «eb:…», texto original y código)."""
    tx = repo.add_transaction(cuenta, cents, descripcion, dia, "gasto", category=categoria,
                              external_id=f"eb:prueba{next(_n)}", adjust_balance=False)
    with db.connect() as con:
        con.execute("UPDATE transactions SET raw_description = ?, bank_code = ?, bank_auto = ? WHERE id = ?",
                    (raw, code, auto, tx))
    return tx


def saldos(boursobank=0, revolut=0):
    repo.set_balance("boursobank", boursobank)
    repo.set_balance("revolut", revolut)


def nomina_llegada(dia=date(2026, 5, 28), cents=180000):
    repo.add_transaction("boursobank", cents, "Empresa Inventada SL", dia, "ingreso", adjust_balance=False)


def historia():
    """Abril y mayo completos: cada mes 600 € con tarjeta (comida) y 400 € de una transferencia a otra persona."""
    repo.add_transaction("revolut", 100, "Café", date(2026, 3, 31), "gasto", adjust_balance=False)
    for mes in (4, 5):
        banco("revolut", 60000, "Super Inventado", date(2026, mes, 10), "CARTE X1234 SUPER INVENTADO", "comida")
        banco("boursobank", 40000, "Fulano Inventado", date(2026, mes, 12), "VIR SEPA Fulano Inventado")


def opcion(r, clave):
    return next(o for o in r["opciones"] if o["clave"] == clave)


# ───────────────────────── funciones puras ─────────────────────────

def test_mediana():
    assert consejo.mediana([]) == 0
    assert consejo.mediana([5]) == 5
    assert consejo.mediana([9, 1, 5]) == 5
    assert consejo.mediana([1, 2, 4, 100]) == 3


def test_proyectar_dia_a_dia():
    hoy = date(2026, 3, 10)
    eventos = [{"day": date(2026, 3, 5), "cents": -20000},      # vencido: se aplica hoy
               {"day": date(2026, 3, 28), "cents": 150000},
               {"day": date(2026, 5, 1), "cents": -99999}]      # fuera del horizonte: no cuenta
    curva = consejo.proyectar(hoy, 100000, eventos, 30000, date(2026, 4, 9))
    assert len(curva) == 31 and curva[0] == {"day": hoy, "saldo_cents": 80000}
    assert curva[1]["saldo_cents"] == 79000                     # 300 € al mes = 10 € al día, desde mañana
    assert curva[17]["saldo_cents"] == 80000 - 17000            # 27 de marzo, víspera de la nómina
    assert curva[18]["saldo_cents"] == 80000 - 18000 + 150000
    assert curva[30]["saldo_cents"] == 80000 - 30000 + 150000   # 30 días = un mes entero de gasto
    assert consejo.punto_mas_bajo(curva) == {"cents": 63000, "day": date(2026, 3, 27)}


def test_proyectar_no_pierde_centimos():
    curva = consejo.proyectar(date(2026, 1, 1), 0, [], 1000, date(2026, 1, 31))
    assert curva[-1]["saldo_cents"] == -1000 and curva[1]["saldo_cents"] == -33


def test_cuotas_que_cruzan_meses_y_anios():
    pagos = consejo.repartir_cuotas(100000, 3, date(2026, 12, 31))
    assert [p["day"] for p in pagos] == [date(2026, 12, 31), date(2027, 1, 31), date(2027, 2, 28)]
    assert [-p["cents"] for p in pagos] == [33333, 33333, 33334]
    assert sum(-p["cents"] for p in pagos) == 100000


def test_recorte_de_ahorro_necesario():
    hoy, hasta = date(2026, 6, 1), date(2026, 6, 30)
    ahorro = {"day": hoy, "cents": -50000, "tipo": "ahorro"}
    assert consejo.recorte_necesario(hoy, 100000, [dict(ahorro)], 0, hasta, 10000) == 0
    assert consejo.recorte_necesario(hoy, 55000, [dict(ahorro)], 0, hasta, 10000) == 5000
    assert consejo.recorte_necesario(hoy, 5000, [dict(ahorro)], 0, hasta, 10000) is None    # ni sin ahorrar
    # Un ahorro posterior al día más bajo no arregla ese día
    tarde = {"day": date(2026, 6, 20), "cents": -50000, "tipo": "ahorro"}
    compra = {"day": hoy, "cents": -60000, "tipo": "compra"}
    assert consejo.recorte_necesario(hoy, 55000, [tarde, compra], 0, hasta, 10000) is None


def test_evaluar_veredictos():
    hoy, hasta = date(2026, 6, 1), date(2026, 6, 30)
    eventos = [{"day": hoy, "cents": -50000, "tipo": "ahorro"}]
    compra = lambda c: [{"day": hoy, "cents": -c, "tipo": "compra"}]      # noqa: E731
    r = consejo.evaluar(hoy, 100000, eventos, compra(30000), 0, hasta, 10000)
    assert (r["veredicto"], r["minimo_cents"], r["margen_cents"], r["baja_del_colchon"]) == ("cabe", 20000, 10000, False)
    r = consejo.evaluar(hoy, 100000, eventos, compra(45000), 0, hasta, 10000)
    assert (r["veredicto"], r["recorte_ahorro_cents"], r["baja_de_cero"], r["baja_del_colchon"]) == \
        ("cabe_recortando_ahorro", 5000, False, True)
    r = consejo.evaluar(hoy, 100000, eventos, compra(120000), 0, hasta, 10000)
    assert (r["veredicto"], r["recorte_ahorro_cents"], r["baja_de_cero"]) == ("no_cabe", None, True)
    assert eventos == [{"day": hoy, "cents": -50000, "tipo": "ahorro"}]      # no toca lo que recibe


def test_mes_de_llenado():
    assert consejo.mes_de_llenado(HOY, 600000, 60000) == date(2027, 4, 1)
    assert consejo.mes_de_llenado(HOY, 60000, 60000) == date(2026, 7, 1)
    assert consejo.mes_de_llenado(HOY, 0, 60000) == date(2026, 6, 1)
    assert consejo.mes_de_llenado(HOY, 1000, 0) is None and consejo.mes_de_llenado(HOY, 1000, -5) is None


# ───────────────────────── ¿cabe esta compra? ─────────────────────────

def test_compra_cabe_recortando_o_no_cabe(empty_db):
    saldos(300000, 20000)
    nomina_llegada()
    r = consejo.puedo_permitirmelo(50000, today=HOY)
    # Hoy se apartan los 600 € de ahorro y los 150 € de mamá que faltan: 3.200 − 750 = 2.450
    assert r["disponible_hoy_cents"] == 320000 and r["hasta"] == date(2026, 7, 31)
    assert (r["sin_compra"]["minimo_cents"], r["sin_compra"]["dia_minimo"], r["sin_compra"]["veredicto"]) == \
        (245000, HOY, "cabe")
    assert [n["day"] for n in r["nominas"]] == [date(2026, 6, 28), date(2026, 7, 28)]
    assert r["nominas"][0]["cents"] == 180000
    assert r["ahorro"] == {"previsto_periodo_cents": 60000, "hecho_periodo_cents": 0, "falta_periodo_cents": 60000,
                           "previsto_en_horizonte_cents": 180000}
    ahora = opcion(r, "ahora")
    assert (ahora["veredicto"], ahora["minimo_cents"], ahora["ahorro_posible_cents"]) == ("cabe", 195000, 180000)
    assert r["pedida"] == "ahora" and r["colchon_seguridad_cents"] == 10000
    assert any("No se resta gasto del día a día" in s for s in r["supuestos"])

    r = consejo.puedo_permitirmelo(240000, today=HOY)
    ahora, luego = opcion(r, "ahora"), opcion(r, "mes_que_viene")
    assert (ahora["veredicto"], ahora["minimo_cents"], ahora["recorte_ahorro_cents"]) == \
        ("cabe_recortando_ahorro", 5000, 5000)
    assert ahora["ahorro_posible_cents"] == 175000 and ahora["baja_del_colchon"] and not ahora["baja_de_cero"]
    # El mes que viene (el 1 de julio) ya ha entrado la nómina del 28: cabe sin tocar el ahorro
    assert luego["pagos"] == [{"day": date(2026, 7, 1), "cents": 240000}]
    assert (luego["veredicto"], luego["minimo_cents"], luego["dia_minimo"]) == ("cabe", 110000, date(2026, 7, 1))

    r = consejo.puedo_permitirmelo(400000, "mes_que_viene", today=HOY)
    assert r["pedida"] == "mes_que_viene"
    assert opcion(r, "ahora")["veredicto"] == "no_cabe" and opcion(r, "ahora")["recorte_ahorro_cents"] is None
    assert opcion(r, "ahora")["ahorro_posible_cents"] == 0


def test_colchon_de_seguridad_es_un_ajuste(empty_db):
    saldos(300000, 20000)
    nomina_llegada()
    assert opcion(consejo.puedo_permitirmelo(150000, today=HOY), "ahora")["veredicto"] == "cabe"
    repo.set_cents(consejo.COLCHON_KEY, 100000)
    r = consejo.puedo_permitirmelo(150000, today=HOY)
    assert r["colchon_seguridad_cents"] == 100000
    assert (opcion(r, "ahora")["veredicto"], opcion(r, "ahora")["recorte_ahorro_cents"]) == ("cabe_recortando_ahorro", 5000)


def test_sin_nomina_en_el_reparto(empty_db):
    saldos(50000, 0)
    repo.set_cents("salary_cents", 0)
    r = consejo.puedo_permitirmelo(10000, today=HOY)
    assert r["nominas"] == []
    assert any("No hay importe de nómina" in a for a in r["avisos"])
    assert any("No se cuenta ninguna nómina" in s for s in r["supuestos"])
    assert consejo.propuesta_reparto(HOY)["se_puede_proponer"] is False


def test_dia_de_cobro_pasado_sin_nomina(empty_db):
    saldos(50000, 0)
    # 18 días después del día de cobro y sin rastro de la nómina: no se cuenta la de este periodo
    r = consejo.ingreso_esperado(HOY, date(2026, 7, 31))
    assert r["llegada_este_periodo"] is False and r["fechas"] == [date(2026, 6, 28), date(2026, 7, 28)]
    assert any("No encuentro la nómina" in a for a in r["avisos"])
    # 5 días después: se supone que entra mañana
    pronto = date(2026, 6, 2)
    r = consejo.ingreso_esperado(pronto, date(2026, 7, 31))
    assert r["fechas"] == [date(2026, 6, 3), date(2026, 6, 28), date(2026, 7, 28)]
    assert any("supongo que entra mañana" in a for a in r["avisos"])
    # Ya llegó: ni aviso ni nómina repetida
    nomina_llegada()
    r = consejo.ingreso_esperado(HOY, date(2026, 7, 31))
    assert r["llegada_este_periodo"] is True and r["llegada_cents"] == 180000 and r["avisos"] == []
    assert r["fechas"] == [date(2026, 6, 28), date(2026, 7, 28)]


def test_saldo_negativo(empty_db):
    saldos(-5000, 0)
    nomina_llegada()
    r = consejo.puedo_permitirmelo(1000, today=HOY)
    assert r["disponible_hoy_cents"] == -5000
    assert r["sin_compra"]["baja_de_cero"] and r["sin_compra"]["veredicto"] == "no_cabe"
    assert r["sin_compra"]["minimo_cents"] == -5000 - 75000
    assert all(o["veredicto"] == "no_cabe" and o["baja_de_cero"] for o in r["opciones"])
    assert r["avisos"][0].startswith("Ojo: incluso sin la compra")


def test_saldo_que_hucha_no_lleva_al_dia_baja_la_fiabilidad(empty_db):
    historia()
    nomina_llegada()                    # nadie ha puesto nunca el saldo de las cuentas
    r = consejo.puedo_permitirmelo(1000, today=HOY)
    assert r["fiabilidad"] == "baja" and any("no está al día" in a for a in r["avisos"])
    saldos(300000, 100)                 # con los dos saldos puestos, manda la historia (dos meses: media)
    r = consejo.puedo_permitirmelo(1000, today=HOY)
    assert r["fiabilidad"] == "media" and not any("no está al día" in a for a in r["avisos"])


def test_compra_a_plazos_cruza_meses(empty_db):
    hoy = date(2026, 12, 20)            # periodo del 28 de noviembre al 27 de diciembre
    saldos(115000, 0)
    nomina_llegada(date(2026, 11, 28))
    r = consejo.puedo_permitirmelo(60000, cuotas=3, today=hoy)
    assert r["pedida"] == "cuotas" and r["hasta"] == date(2027, 1, 31)
    plazos = opcion(r, "cuotas")
    assert plazos["cuotas"] == 3 and plazos["etiqueta"] == "Comprarlo ahora en 3 cuotas"
    assert plazos["pagos"] == [{"day": date(2026, 12, 20), "cents": 20000}, {"day": date(2027, 1, 20), "cents": 20000}]
    assert plazos["pagos_despues_cents"] == 20000         # la de febrero queda fuera del horizonte
    # Hoy: 1.150 − 750 del reparto = 400; con la compra entera, −200; con una cuota, 200
    assert (opcion(r, "ahora")["minimo_cents"], plazos["minimo_cents"]) == (-20000, 20000)
    assert opcion(r, "ahora")["veredicto"] == "cabe_recortando_ahorro" and plazos["veredicto"] == "cabe"
    assert [n["day"] for n in r["nominas"]] == [date(2026, 12, 28), date(2027, 1, 28)]
    with pytest.raises(ValueError):
        consejo.puedo_permitirmelo(60000, cuotas=1, today=hoy)
    with pytest.raises(ValueError):
        consejo.puedo_permitirmelo(0, today=hoy)
    with pytest.raises(ValueError):
        consejo.puedo_permitirmelo(100, "ayer", today=hoy)


def test_cuota_aplazada_y_suscripcion_se_restan_en_su_dia(empty_db):
    saldos(300000, 0)
    nomina_llegada()
    with db.connect() as con:
        plan = con.execute("INSERT INTO deferred_plans (name, provider, total_cents, account) VALUES (?,?,?,?)",
                           ("Sofá", "Tienda", 60000, "Revolut")).lastrowid
        for due, paid in (("2026-06-01", 0), ("2026-07-20", 0), ("2026-08-20", 0), ("2026-05-01", 1)):
            con.execute("INSERT INTO deferred_installments (plan_id, due_date, amount_cents, paid) VALUES (?,?,?,?)",
                        (plan, due, 15000, paid))
    eventos, avisos = consejo.cargos(HOY, date(2026, 7, 31))
    assert [(e["day"], e["cents"], e["tipo"]) for e in eventos] == \
        [(date(2026, 6, 1), -15000, "cuota"), (date(2026, 7, 20), -15000, "cuota")]
    assert eventos[0]["vencida"] is True and "1 cuota vencida" in avisos[0]
    r = consejo.puedo_permitirmelo(1000, today=HOY)
    assert r["sin_compra"]["minimo_cents"] == 300000 - 75000 - 15000       # la vencida cuenta hoy
    s = consejo.situacion(HOY)
    assert s["por_cobrar_mes_que_viene"]["total_cents"] == 15000
    assert s["disponible_cents"] == 300000 and s["nomina"]["llegada_este_periodo"] is True


# ───────────────────────── transferencias a otras personas ─────────────────────────

def test_transferencias_a_otros_se_detectan(empty_db):
    historia()
    banco("revolut", 7000, "To Mengana Inventada", date(2026, 4, 20), "To Mengana Inventada", code="TRANSFER")
    banco("boursobank", 3000, "Gimnasio", date(2026, 4, 21), "PRLV SEPA GIMNASIO INVENTADO")      # recibo: es gasto
    banco("boursobank", 9000, "Alquiler", date(2026, 4, 22), "VIR SEPA Casero Inventado", auto="manual")  # ya revisada
    repo.add_transaction("revolut", 5000, "Transferencia a un amigo", date(2026, 4, 23), "gasto", adjust_balance=False)
    t = consejo.transferencias_a_otros(date(2026, 4, 1), date(2026, 4, 30))
    assert (t["cents"], t["count"]) == (47000, 2)
    assert t["por_categoria"] == {repo.NO_CATEGORY: 47000}
    assert consejo.transferencias_a_otros(date(2026, 4, 1), date(2026, 4, 30), ("revolut",))["cents"] == 7000
    aviso = consejo.aviso_transferencias(date(2026, 4, 1), date(2026, 4, 30), "en abril")
    assert (aviso["cents"], aviso["count"]) == (47000, 2)
    assert aviso["pct"] == round(100 * 47000 / 124000)
    assert aviso["texto"].startswith("En abril el gasto incluye 470,00 € en transferencias a otras personas (2)")
    assert "Inventad" not in aviso["texto"]                     # nunca nombres
    assert consejo.aviso_transferencias(date(2026, 1, 1), date(2026, 1, 31)) is None


def test_gasto_habitual_con_y_sin_transferencias(empty_db):
    historia()
    g = consejo.gasto_habitual(HOY)
    assert (g["meses"], g["n"], g["base"]) == (["2026-04", "2026-05"], 2, "meses_completos")
    assert (g["total_cents"], g["total_sin_transferencias_cents"], g["transferencias_cents"]) == (100000, 60000, 40000)
    assert (g["dia_a_dia_cents"], g["dia_a_dia_sin_transferencias_cents"]) == (100000, 60000)
    assert g["pct_transferencias"] == 40
    cats = {c["key"]: (c["cents"], c["sin_transferencias_cents"]) for c in g["categorias"]}
    assert cats == {"comida": (60000, 60000), repo.NO_CATEGORY: (40000, 0)}
    assert g["fiabilidad"] == "media" and g["fiabilidad_dia_a_dia"] == "media"
    assert any("Solo hay 2 meses completos" in a for a in g["avisos"])
    assert any("transferencias a otras personas" in a and "400,00" in a and "40 %" in a for a in g["avisos"])
    assert "Inventad" not in " ".join(g["avisos"])
    # La proyección usa el día a día SIN transferencias
    saldos(300000, 0)
    nomina_llegada()
    r = consejo.puedo_permitirmelo(1000, today=HOY)
    assert (r["gasto_dia_a_dia_mes_cents"], r["gasto_dia_a_dia_con_transferencias_cents"]) == (60000, 100000)


def test_gasto_habitual_sin_historia_y_con_el_mes_en_curso(empty_db):
    g = consejo.gasto_habitual(HOY)
    assert g["base"] == "sin_datos" and g["fiabilidad"] == "baja" and g["total_cents"] == 0
    repo.add_transaction("revolut", 15000, "Compra", date(2026, 6, 3), "gasto", adjust_balance=False)
    g = consejo.gasto_habitual(HOY)                       # 150 € en 15 días -> 300 € al mes
    assert (g["base"], g["total_cents"], g["fiabilidad"], g["n"]) == ("mes_en_curso", 30000, "baja", 0)
    assert "estimación" in g["avisos"][0]


def test_seis_meses_como_mucho_y_mediana(empty_db):
    repo.add_transaction("revolut", 100, "Café", date(2025, 9, 30), "gasto", adjust_balance=False)
    importes = {(2025, 10): 10000, (2025, 11): 90000, (2025, 12): 20000, (2026, 1): 30000, (2026, 2): 50000,
                (2026, 3): 40000, (2026, 4): 60000, (2026, 5): 500000}
    for (anio, mes), cents in importes.items():
        banco("revolut", cents, "Super Inventado", date(anio, mes, 10), "CARTE X1234 SUPER INVENTADO", "comida")
    g = consejo.gasto_habitual(HOY)
    assert g["meses"] == ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05"]
    assert g["total_cents"] == 45000                      # la mediana no se deja arrastrar por el mes raro
    assert g["fiabilidad"] == "alta" and g["avisos"] == []


# ───────────────────────── LEP y reparto ─────────────────────────

def test_objetivo_lep_ritmo_del_reparto(empty_db):
    repo.set_balance("lep", 400000)
    o = consejo.objetivo_lep(HOY)
    assert (o["techo_cents"], o["saldo_cents"], o["falta_cents"], o["lleno"], o["pct"]) == (1000000, 400000, 600000, False, 40)
    assert (o["base"], o["ritmo_cents"], o["mes_lleno"]) == ("reparto", 60000, date(2027, 4, 1))
    assert o["texto"] == "Te faltan 6.000,00 € para llenar el LEP · a este ritmo, en abril de 2027"
    repo.set_cents(consejo.LEP_TECHO_KEY, 460000)         # el tope es un ajuste
    o = consejo.objetivo_lep(HOY)
    assert o["falta_cents"] == 60000 and o["texto"].endswith("en julio")


def test_objetivo_lep_ritmo_de_las_aportaciones(empty_db):
    repo.add_transfer("boursobank", "lep", 10000, date(2026, 3, 5))
    repo.add_transfer("boursobank", "lep", 50000, date(2026, 4, 10))
    repo.add_transfer("boursobank", "lep", 50000, date(2026, 5, 10))
    repo.add_transfer("lep", "boursobank", 20000, date(2026, 5, 20))        # una retirada resta
    repo.add_transaction("lep", 900, "Intereses", date(2026, 5, 31), "ingreso")   # los intereses no son aportación
    repo.add_transfer("boursobank", "lep", 70000, date(2026, 6, 2))         # el mes en curso no cuenta
    repo.set_balance("lep", 920000)
    o = consejo.objetivo_lep(HOY)
    assert (o["base"], o["meses"], o["ritmo_cents"]) == ("aportaciones", 2, 40000)
    assert o["mes_lleno"] == date(2026, 8, 1) and "orientativo" in o["avisos"][0]
    # Sacando más de lo que se mete, no se llena
    repo.add_transfer("lep", "boursobank", 200000, date(2026, 4, 25))
    repo.set_balance("lep", 920000)
    o = consejo.objetivo_lep(HOY)
    assert o["ritmo_cents"] < 0 and o["mes_lleno"] is None and o["texto"] == "Te faltan 800,00 € para llenar el LEP"
    assert any("no se llena" in a for a in o["avisos"])


def test_lep_lleno_y_reparto_de_una_aportacion(empty_db):
    repo.set_balance("lep", 990000)
    assert consejo.repartir_aportacion(5000) == [("lep", 5000)]
    assert consejo.repartir_aportacion(30000) == [("lep", 10000), ("livret_a", 20000)]
    repo.set_balance("lep", 1000000)
    o = consejo.objetivo_lep(HOY)
    assert o["lleno"] and o["pct"] == 100 and o["mes_lleno"] is None
    assert o["texto"] == "El LEP está lleno: lo siguiente que ahorres, al Livret A."
    assert consejo.repartir_aportacion(30000) == [("livret_a", 30000)]


def test_propuesta_de_reparto(empty_db):
    historia()
    p = consejo.propuesta_reparto(HOY)
    # 1.800 − 150 (mamá) − 600 (día a día sin transferencias) − 90 (5 % de margen) = 960
    assert (p["nomina_cents"], p["mama_cents"], p["dia_a_dia_cents"], p["margen_cents"], p["sobrante_cents"]) == \
        (180000, 15000, 60000, 9000, 96000)
    assert p["dia_a_dia_con_transferencias_cents"] == 100000
    assert p["se_puede_proponer"] is True
    assert p["propuesta"] == {"ahorro_cents": 96000, "revolut_semanal_cents": 14000}   # 600 € al mes ≈ 138,46 a la semana
    assert p["actual"] == {"ahorro_cents": 60000, "revolut_semanal_cents": 4000}
    assert p["cambios"] == {"ahorro": 96000, "revolut_semanal": 14000}
    assert p["destino_ahorro"].startswith("Primero el LEP") and p["fiabilidad"] == "media"
    assert any("transferencias a otras personas" in a for a in p["avisos"])


def test_propuesta_de_reparto_sin_base_o_sin_que_cierre(empty_db):
    p = consejo.propuesta_reparto(HOY)                    # sin historia
    assert p["se_puede_proponer"] is False and p["propuesta"] is None and p["cambios"] == {}
    assert any("no hay base" in a for a in p["avisos"])
    historia()
    repo.set_cents("salary_cents", 70000)                 # 700 − 150 − 600 − 35 < 0
    p = consejo.propuesta_reparto(HOY)
    assert p["sobrante_cents"] == -8500 and p["se_puede_proponer"] is False and p["cambios"] == {}
    assert any("las cuentas no cierran" in a and "85,00" in a for a in p["avisos"])


# ───────────────────────── lo que encontró la revisión ─────────────────────────

def test_fiabilidad_baja_cuando_pesan_las_transferencias(empty_db):
    """La proyección usa el día a día SIN transferencias a otras personas: si pesan mucho, no puede
    decirse «fiabilidad alta», y se dice cuánto cambia la cuenta si sí son gasto."""
    saldos(300000, 20000)
    nomina_llegada()
    repo.add_transaction("revolut", 100, "Café", date(2026, 1, 31), "gasto", adjust_balance=False)
    for mes in (2, 3, 4, 5):                                   # 4 meses completos: por historia sería «alta»
        banco("revolut", 60000, "Super Inventado", date(2026, mes, 10), "CARTE X1234 SUPER INVENTADO", "comida")
        banco("boursobank", 60000, "Fulano Inventado", date(2026, mes, 12), "VIR SEPA Fulano Inventado")
    h = consejo.gasto_habitual(HOY)
    assert h["fiabilidad_dia_a_dia"] == "alta" and h["fiabilidad"] == "baja"
    f = consejo.fiabilidad_con_transferencias(h)
    assert (f["fiabilidad"], f["transferencias_cents"], f["pct"]) == ("baja", 60000, 50)
    r = consejo.puedo_permitirmelo(5000, today=HOY)
    assert r["fiabilidad"] == "baja" and r["transferencias_dia_a_dia_mes_cents"] == 60000
    aviso = [a for a in r["avisos"] if "Si sí son gasto" in a]
    assert len(aviso) == 1 and "600,00 € menos cada mes" in aviso[0] and "Inventad" not in aviso[0]
    p = consejo.propuesta_reparto(HOY)
    assert p["fiabilidad"] == "baja" and any("Si sí son gasto" in a for a in p["avisos"])
    # Con pocas transferencias, manda la historia; entre el 15 y el 40 %, «media».
    assert consejo.fiabilidad_con_transferencias(
        {"dia_a_dia_cents": 100000, "dia_a_dia_sin_transferencias_cents": 90000, "fiabilidad_dia_a_dia": "alta"}
    )["fiabilidad"] == "alta"
    assert consejo.fiabilidad_con_transferencias(
        {"dia_a_dia_cents": 100000, "dia_a_dia_sin_transferencias_cents": 80000, "fiabilidad_dia_a_dia": "alta"}
    )["fiabilidad"] == "media"
    assert consejo.fiabilidad_con_transferencias(
        {"dia_a_dia_cents": 100000, "dia_a_dia_sin_transferencias_cents": 100000, "fiabilidad_dia_a_dia": "media"},
        dudoso=True) == {"fiabilidad": "baja", "transferencias_cents": 0, "pct": 0, "aviso": None}


def test_la_tarjeta_de_debito_diferido_se_resta_de_golpe_en_su_dia(empty_db):
    saldos(300000, 20000)
    nomina_llegada()
    releve = "Relevé différé Carte 4810********1234"
    repo.add_transaction("revolut", 100, "Café", date(2026, 2, 28), "gasto", adjust_balance=False)
    for mes in (3, 4, 5):
        banco("revolut", 30000, "Super Inventado", date(2026, mes, 10), "CARTE X1234 SUPER INVENTADO", "comida")
    # Una sola liquidación no es costumbre: nada cambia.
    banco("boursobank", 50000, "Liquidación", date(2026, 5, 2), releve)
    assert consejo.liquidacion_tarjeta(HOY) == {"cents": 0, "dia": 1, "n": 1}
    r = consejo.puedo_permitirmelo(5000, today=HOY)
    assert r["tarjeta_diferida_mes_cents"] == 0 and r["gasto_dia_a_dia_mes_cents"] == 30000
    # Dos meses seguidos (abril y mayo): la mediana sale de golpe a primeros de mes, no a trocitos.
    banco("boursobank", 30000, "Liquidación", date(2026, 4, 2), releve)
    assert consejo.liquidacion_tarjeta(HOY) == {"cents": 40000, "dia": 2, "n": 2}
    h = consejo.gasto_habitual(HOY)["dia_a_dia_sin_transferencias_cents"]
    assert h == 60000                                          # mediana de 300, 600 y 800
    plan = consejo._plan(HOY, date(2026, 7, 31))
    assert plan["gasto_mensual_cents"] == 20000 and plan["tarjeta_diferida_cents"] == 40000
    tarjeta = [(e["day"], e["cents"]) for e in plan["eventos"] if e["tipo"] == "tarjeta"]
    # Junio aún no ha traído la suya (se resta hoy, vencida) y la de julio llega el 2.
    assert tarjeta == [(date(2026, 6, 2), -40000), (date(2026, 7, 2), -40000)]
    banco("boursobank", 41000, "Liquidación", date(2026, 6, 1), releve)        # la de junio ya llegó
    plan = consejo._plan(HOY, date(2026, 7, 31))
    assert [(e["day"], e["cents"]) for e in plan["eventos"] if e["tipo"] == "tarjeta"] == [(date(2026, 7, 2), -40000)]
    r = consejo.puedo_permitirmelo(5000, today=HOY)
    assert r["tarjeta_diferida_mes_cents"] == 40000 and r["gasto_dia_a_dia_mes_cents"] == 20000
    assert any("Tarjeta de débito diferido" in s and "400,00 €" in s for s in r["supuestos"])
    # La curva: el 2 de julio baja el cargo entero además del goteo diario.
    curva = {p["day"]: p["saldo_cents"] for p in consejo.proyectar(
        HOY, plan["saldo"]["cents"], plan["eventos"], plan["gasto_mensual_cents"], date(2026, 7, 31))}
    assert curva[date(2026, 7, 1)] - curva[date(2026, 7, 2)] >= 40000
