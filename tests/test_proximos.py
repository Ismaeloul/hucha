"""Próximos pagos: la ventana (esta semana y la que viene), el aviso y la sección de Inicio."""
import re
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import bank_sync, db, proximos, repo
from app.web import eur


def _cliente():
    from app.main import app
    return TestClient(app)


def sub(id=1, name="Musica", day=15, cents=999, account="Boursobank", trial=None, **extra):
    return {"id": id, "name": name, "billing_day": day, "eur_cents": cents, "account": account,
            "trial_day": trial, "refund_pct": 0, "shared": 0, "received_cents": 0} | extra


def plan(id=1, name="Sofa", provider="Klarna", account="Revolut", cuotas=()):
    return {"id": id, "name": name, "provider": provider, "account": account,
            "installments": [{"id": 100 * id + n, "due": d, "amount_cents": c, "paid": p}
                             for n, (d, c, p) in enumerate(cuotas)]}


def dias(result):
    return [(f["title"], f["day"]) for f in result["filas"]]


def texto(html):
    """El HTML sin etiquetas y con los espacios juntados: lo que se lee en pantalla."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html))


# ───────────────────────── fechas (puro) ─────────────────────────

def test_ventana_de_lunes_a_domingo():
    lunes = date(2026, 12, 14)
    v = proximos.ventana(lunes)
    assert v["esta_fin"] == date(2026, 12, 20) and v["proxima_fin"] == date(2026, 12, 27) == v["fin"]
    miercoles = proximos.ventana(date(2026, 12, 16))
    assert (miercoles["esta_fin"], miercoles["fin"]) == (date(2026, 12, 20), date(2026, 12, 27))


def test_ventana_en_domingo_esta_semana_es_solo_hoy():
    domingo = date(2026, 12, 20)
    assert domingo.weekday() == 6
    v = proximos.ventana(domingo)
    assert v["esta_fin"] == domingo and v["proxima_fin"] == date(2026, 12, 27)
    r = proximos.montar(domingo, [sub(1, "Hoy", 20), sub(2, "Lunes", 21), sub(3, "Domingo", 27), sub(4, "Fuera", 28)], [])
    assert [(f["title"], f["group"]) for f in r["filas"]] == [("Hoy", "esta"), ("Lunes", "proxima"), ("Domingo", "proxima")]
    assert r["siguiente"]["title"] == "Fuera"


def test_ultima_semana_de_diciembre_entra_en_enero():
    hoy = date(2026, 12, 29)                      # martes
    v = proximos.ventana(hoy)
    assert v["esta_fin"] == date(2027, 1, 3) and v["fin"] == date(2027, 1, 10)
    r = proximos.montar(hoy, [sub(1, "Dia 2", 2), sub(2, "Dia 31", 31), sub(3, "Dia 8", 8), sub(4, "Dia 11", 11),
                              sub(5, "Dia 28", 28)], [])
    assert dias(r) == [("Dia 31", date(2026, 12, 31)), ("Dia 2", date(2027, 1, 2)), ("Dia 8", date(2027, 1, 8))]
    assert [f["group"] for f in r["filas"]] == ["esta", "esta", "proxima"]
    assert r["filas"][1]["date_text"] == "sáb 2 ene 2027"        # otro año: se dice
    assert r["siguiente"]["day"] == date(2027, 1, 11)


def test_dia_31_en_meses_cortos():
    # abril tiene 30 días: lo del día 31 se cobra el 30
    assert proximos.dia_de_cobro(31, date(2027, 4, 26)) == (date(2027, 4, 30), False)
    # febrero: el 28 (2027) o el 29 (2028, bisiesto)
    assert proximos.dia_de_cobro(31, date(2027, 2, 22))[0] == date(2027, 2, 28)
    assert proximos.dia_de_cobro(30, date(2028, 2, 22))[0] == date(2028, 2, 29)
    # pasado el último día de febrero, el siguiente es el 31 de marzo (no el 28)
    assert proximos.dia_de_cobro(31, date(2027, 3, 1))[0] == date(2027, 3, 31)
    r = proximos.montar(date(2027, 2, 22), [sub(1, "Fin de mes", 31)], [])
    assert dias(r) == [("Fin de mes", date(2027, 2, 28))] and r["filas"][0]["group"] == "esta"
    # un día de cobro imposible no rompe nada
    assert proximos.dia_de_cobro(0, date(2027, 2, 22))[0] == date(2027, 3, 1)
    assert proximos.dia_de_cobro("x", date(2027, 2, 22))[0] == date(2027, 3, 1)


def test_hoy_mismo_cuenta_y_ayer_ya_es_el_mes_que_viene():
    hoy = date(2026, 12, 16)
    assert proximos.dia_de_cobro(16, hoy)[0] == hoy
    assert proximos.dia_de_cobro(15, hoy)[0] == date(2027, 1, 15)
    r = proximos.montar(hoy, [sub(1, "De hoy", 16), sub(2, "De ayer", 15)], [])
    assert dias(r) == [("De hoy", hoy)]
    assert r["filas"][0]["when"] == "hoy" and r["filas"][0]["warn"] and r["aviso_count"] == 1


def test_prueba_gratis_que_acaba_dentro_de_la_ventana():
    hoy = date(2026, 12, 16)
    # gratis hasta el 18: el primer cobro es el primer día 20 desde entonces
    assert proximos.dia_de_cobro(20, hoy, date(2026, 12, 18)) == (date(2026, 12, 20), True)
    # gratis hasta el 22 con cobro el día 20: el del 20 de diciembre NO se cobra, el primero es en enero
    assert proximos.dia_de_cobro(20, hoy, date(2026, 12, 22)) == (date(2027, 1, 20), True)
    # la prueba acabó hace meses: cobro normal, ya no es «el primero»
    assert proximos.dia_de_cobro(20, hoy, date(2026, 6, 1)) == (date(2026, 12, 20), False)
    r = proximos.montar(hoy, [sub(1, "Acaba ya", 20, trial=date(2026, 12, 18)),
                              sub(2, "Sigue gratis", 20, trial=date(2026, 12, 22))], [])
    assert dias(r) == [("Acaba ya", date(2026, 12, 20))]
    assert r["filas"][0]["label"] == "Primer cobro tras la prueba gratis" and r["filas"][0]["first_charge"]
    assert r["total_cents"] == 999                       # precio entero: ya no es gratis


def test_misma_regla_que_repo_para_el_proximo_cobro(empty_db):
    """`dia_de_cobro` y `repo.load_subscriptions` no pueden discrepar: se comprueba un año entero."""
    with db.connect() as con:
        for n, (day, trial) in enumerate([(1, None), (15, None), (29, None), (31, None), (20, "2027-03-18"),
                                          (31, "2027-01-31"), (5, "2027-06-05")]):
            con.execute("INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account,"
                        " shared, platform, received_cents, refund_pct, trial_until) VALUES (?,500,'EUR','FR',?,"
                        "'Revolut',0,NULL,0,0,?)", (f"S{n}", day, trial))
    hoy = date(2026, 12, 1)
    for _ in range(400):
        for s in repo.load_subscriptions(hoy)[0]:
            assert proximos.dia_de_cobro(s["billing_day"], hoy, s["trial_day"]) == (s["next"], s["is_first_charge"]), (hoy, s["name"])
        hoy += timedelta(days=1)


def test_cuotas_pagadas_vencidas_y_ultima():
    hoy = date(2026, 12, 16)
    p = plan(7, "Sofa", "Klarna", "Revolut", [
        (date(2026, 10, 18), 5000, 1),      # pagada: no sale
        (date(2026, 11, 18), 5000, 0),      # sin pagar y pasada: vencida
        (date(2026, 12, 18), 5000, 0),      # esta semana
        (date(2027, 1, 18), 5000, 0)])      # fuera de la ventana
    ya_pagada = plan(8, "Movil", "", "Boursobank", [(date(2026, 12, 17), 3000, 1), (date(2026, 12, 24), 3000, 0)])
    r = proximos.montar(hoy, [], [p, ya_pagada])
    assert [(f["title"], f["label"], f["group"]) for f in r["filas"]] == [
        ("Sofa", "Cuota 2 de 4 · Klarna", "vencidas"),
        ("Sofa", "Cuota 3 de 4 · Klarna", "esta"),
        ("Movil", "Cuota 2 de 2", "proxima")]
    vencida, esta, ultima = r["filas"]
    assert vencida["overdue"] and vencida["when"] == "hace 28 días" and not vencida["warn"]
    assert esta["when"] == "en 2 días" and esta["warn"] and not esta["last"]
    assert ultima["last"] and not ultima["warn"]                     # el 24 queda a 8 días
    assert all(f["href"] == f"/aplazados#plan-{f['plan_id']}" for f in r["filas"])
    assert r["grupos"][0]["key"] == "vencidas"
    # las vencidas van aparte: ni en el total ni en la cuenta del aviso
    assert r["total_cents"] == 8000 and r["vencidas_cents"] == 5000 and r["vencidas_count"] == 1
    assert r["aviso_count"] == 1
    assert r["siguiente"]["day"] == date(2027, 1, 18)


def test_plan_que_termina_deja_de_salir():
    hoy = date(2026, 12, 16)
    p = plan(1, "Sofa", "Klarna", "Revolut", [(date(2026, 11, 17), 5000, 1), (date(2026, 12, 17), 5000, 1)])
    r = proximos.montar(hoy, [], [p])
    assert r["filas"] == [] and r["hay_algo"] and r["siguiente"] is None
    assert proximos.montar(hoy, [], [])["hay_algo"] is False


def test_cuando_y_orden():
    hoy = date(2026, 12, 16)
    assert [proximos.cuando(hoy + timedelta(days=n), hoy) for n in (0, 1, 2, 5, -1, -3)] == [
        "hoy", "mañana", "en 2 días", "en 5 días", "ayer", "hace 3 días"]
    assert proximos.fecha(date(2026, 12, 21), hoy) == "lun 21 dic"
    r = proximos.montar(hoy, [sub(1, "Zeta", 17), sub(2, "alfa", 17), sub(3, "Antes", 16)],
                        [plan(1, "Beta", "PayPal", "Revolut", [(date(2026, 12, 17), 100, 0)])])
    assert [f["title"] for f in r["filas"]] == ["Antes", "alfa", "Beta", "Zeta"]


def test_aviso_configurable_y_ventana_que_se_alarga():
    hoy = date(2026, 12, 16)                 # miércoles; la ventana llega al domingo 27
    subs = [sub(1, "A", 17), sub(2, "B", 21), sub(3, "C", 22), sub(4, "D", 27)]
    assert [f["warn"] for f in proximos.montar(hoy, subs, [], 5)["filas"]] == [True, True, False, False]
    assert [f["warn"] for f in proximos.montar(hoy, subs, [], 1)["filas"]] == [True, False, False, False]
    assert proximos.montar(hoy, subs, [], 14)["aviso_count"] == 4
    # Domingo con aviso de 10 días: lo del día 30 cae fuera de «la semana que viene» pero dentro
    # del aviso, así que se lista (grupo aparte) en vez de avisar de menos días de los pedidos.
    domingo = date(2026, 12, 20)
    r = proximos.montar(domingo, [sub(1, "Lejos", 30), sub(2, "Mas lejos", 31)], [], 10)
    assert r["ventana"]["fin"] == date(2026, 12, 30)
    assert [(f["title"], f["group"], f["warn"]) for f in r["filas"]] == [("Lejos", "despues", True)]
    assert proximos.montar(domingo, [sub(1, "Lejos", 30)], [], 5)["filas"] == []
    # el ajuste: solo enteros de 1 a 14
    assert [proximos.aviso_valido(x) for x in ("1", "14", " 7 ", 3)] == [1, 14, 7, 3]
    assert [proximos.aviso_valido(x) for x in ("0", "15", "", None, "abc", "-3", "2.5")] == [5] * 7


def test_neto_cargo_y_sin_cambio():
    hoy = date(2026, 12, 16)
    subs = [sub(1, "Compartida", 17, 1500, shared=1, received_cents=1000),
            sub(2, "Con devolucion", 17, 2000, refund_pct=50),
            sub(3, "Rara", 18, None),
            sub(4, "Normal", 18, 700)]
    r = proximos.montar(hoy, subs, [])
    por = {f["title"]: f for f in r["filas"]}
    assert (por["Compartida"]["cents"], por["Compartida"]["charge_cents"], por["Compartida"]["differs"]) == (500, 1500, True)
    assert (por["Con devolucion"]["cents"], por["Con devolucion"]["charge_cents"]) == (1000, 2000)
    assert por["Rara"]["cents"] is None and por["Rara"]["charge_cents"] is None and not por["Rara"]["differs"]
    assert not por["Normal"]["differs"]
    assert r["total_cents"] == 500 + 1000 + 700 and r["cargo_cents"] == 1500 + 2000 + 700
    assert r["sin_cambio"] is True
    assert r["grupos"][0]["cents"] == r["total_cents"]


def test_saldo_corto_solo_con_saldo_conocido():
    hoy = date(2026, 12, 16)
    subs = [sub(1, "A", 17, 3000, "Revolut", shared=1, received_cents=2500),     # sale 30,00 aunque te cueste 5,00
            sub(2, "B", 18, 2000, "Boursobank"),
            sub(3, "Tarde", 27, 90000, "Revolut")]                               # fuera del aviso: no cuenta
    cuotas = [plan(1, "Sofa", "Klarna", "Revolut", [(date(2026, 12, 20), 1500, 0), (date(2026, 11, 1), 99999, 0)])]
    r = proximos.montar(hoy, subs, cuotas, 5, balances={"revolut": 4000, "boursobank": 2000})
    assert r["saldos_cortos"] == [{"account": "Revolut", "balance_cents": 4000, "due_cents": 4500, "falta_cents": 500}]
    # saldo justo = llega; saldo desconocido = no se dice nada
    assert proximos.montar(hoy, subs, cuotas, 5, balances={"revolut": 4500})["saldos_cortos"] == []
    assert proximos.montar(hoy, subs, cuotas, 5, balances={})["saldos_cortos"] == []
    assert proximos.montar(hoy, subs, cuotas, 5)["saldos_cortos"] == []


def test_ya_cobradas_no_se_listan():
    hoy = date(2026, 12, 16)
    r = proximos.montar(hoy, [sub(1, "Cobrada", 17), sub(2, "Pendiente", 17)], [], charged={1})
    assert [f["title"] for f in r["filas"]] == ["Pendiente"]


def test_el_siguiente_de_una_ya_cobrada_es_su_cobro_del_mes_que_viene():
    hoy = date(2026, 12, 16)
    # la única suscripción se cobró dos días antes: no hay nada en la ventana, pero «el siguiente» existe
    r = proximos.montar(hoy, [sub(1, "Cobrada", 18)], [], charged={1})
    assert r["filas"] == [] and r["total_cents"] == 0
    assert (r["siguiente"]["title"], r["siguiente"]["day"]) == ("Cobrada", date(2027, 1, 18))
    assert r["siguiente"]["date_text"] == "lun 18 ene 2027" and r["siguiente"]["group"] == "despues"
    # día 31 cobrado en diciembre: el siguiente es el 31 de enero; y si hay algo antes, gana lo de antes
    r = proximos.montar(date(2026, 12, 28), [sub(1, "Fin de mes", 31), sub(2, "Otra", 15)], [], charged={1})
    assert r["filas"] == [] and (r["siguiente"]["title"], r["siguiente"]["day"]) == ("Otra", date(2027, 1, 15))
    r = proximos.montar(date(2026, 12, 28), [sub(1, "Fin de mes", 31)], [], charged={1})
    assert r["siguiente"]["day"] == date(2027, 1, 31)
    r = proximos.montar(date(2027, 1, 29), [sub(1, "Fin de mes", 31)], [], charged={1})
    assert r["siguiente"]["day"] == date(2027, 2, 28)
    # el primer cobro tras la prueba ya apuntado: el que viene es un cobro normal
    r = proximos.montar(hoy, [sub(1, "Prueba", 18, trial=date(2026, 12, 17))], [], charged={1})
    assert r["siguiente"]["day"] == date(2027, 1, 18) and not r["siguiente"]["first_charge"]


# ───────────────────────── con la base de datos ─────────────────────────

def _sub_db(name, day, cents=999, account="Boursobank", currency="EUR", trial=None, shared=0, received=0):
    with db.connect() as con:
        return con.execute(
            "INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account, shared, platform,"
            " received_cents, refund_pct, trial_until) VALUES (?,?,?,'FR',?,?,?,NULL,?,0,?)",
            (name, cents, currency, day, account, shared, received, trial)).lastrowid


def _plan_db(name, provider, account, cuotas):
    with db.connect() as con:
        pid = con.execute("INSERT INTO deferred_plans (name, provider, total_cents, account) VALUES (?,?,?,?)",
                          (name, provider, sum(c for _, c, _ in cuotas), account)).lastrowid
        for due, cents, paid in cuotas:
            con.execute("INSERT INTO deferred_installments (plan_id, due_date, amount_cents, paid) VALUES (?,?,?,?)",
                        (pid, due.isoformat(), cents, paid))
    return pid


def test_cargar_cruza_de_mes_y_no_contradice_los_cargos_del_mes(empty_db):
    hoy = date(2026, 12, 29)                         # martes; la ventana llega al 10 de enero
    _sub_db("Fin de mes", 31, 1000)
    _sub_db("Enero", 4, 2000, "Revolut")
    _sub_db("Lejos", 20, 3000)
    _plan_db("Sofa", "Klarna", "Revolut", [(date(2026, 12, 30), 5000, 0), (date(2027, 1, 30), 5000, 0)])
    r = proximos.cargar(hoy)
    assert dias(r) == [("Sofa", date(2026, 12, 30)), ("Fin de mes", date(2026, 12, 31)), ("Enero", date(2027, 1, 4))]
    assert r["total_cents"] == 8000 and r["aviso_dias"] == 5
    # Lo de este mes que sale aquí es exactamente lo que queda en «Cargos pendientes este mes»
    _, subs_mes = repo.subscription_charges_due(None, hoy)
    _, cuotas_mes = repo.installments_due(None, hoy)
    del_mes = sorted(f["title"] for f in r["filas"] if f["day"].month == 12)
    assert del_mes == sorted([s["name"] for s in subs_mes] + [c["plan_name"] for c in cuotas_mes])
    # El colchón sigue saliendo solo del mes natural: lo de enero no lo toca
    antes = repo.colchon_real(hoy)["colchon_cents"]
    _sub_db("Otra de enero", 5, 7777)
    assert repo.colchon_real(hoy)["colchon_cents"] == antes
    assert "Otra de enero" in [f["title"] for f in proximos.cargar(hoy)["filas"]]


def test_un_cargo_ya_apuntado_desaparece_de_las_dos_listas(empty_db):
    hoy = date(2026, 12, 29)
    _sub_db("Musica Plus", 31, 1000)
    _sub_db("Video Uno", 2, 1500)                    # se cobra el 2 de enero
    assert [f["title"] for f in proximos.cargar(hoy)["filas"]] == ["Musica Plus", "Video Uno"]
    repo.add_transaction("boursobank", 1000, "MUSICA PLUS SARL", kind="gasto", when=hoy)        # cobrada dos días antes
    repo.add_transaction("boursobank", 1500, "Video Uno", kind="gasto", when=date(2026, 12, 28))  # y esta, cinco
    assert proximos.cargar(hoy)["filas"] == []
    assert repo.subscription_charges_due(None, hoy)[1] == []
    # un gasto con ese nombre pero de hace semanas no cuenta como el cargo que viene
    _sub_db("Gimnasio", 30, 2500)
    repo.add_transaction("boursobank", 2500, "Gimnasio", kind="gasto", when=date(2026, 11, 30))
    assert [f["title"] for f in proximos.cargar(hoy)["filas"]] == ["Gimnasio"]


@pytest.mark.parametrize("del_mes, de_enero, apunte", [
    (("Amazon Prime", 30, 699), ("Amazon", 2, 1299), "AMAZON PRIME FR"),       # el corto es el de enero
    (("Prime Video", 31, 899), ("Prime", 2, 499), "PRIME VIDEO PARIS"),
    (("Tele", 30, 500), ("Tele", 2, 500), "TELE SAS"),                         # dos con el mismo nombre
])
def test_nombres_que_se_contienen_no_contradicen_los_cargos_del_mes(empty_db, del_mes, de_enero, apunte):
    """Un movimiento vale para una sola suscripción. Si la de enero se lo quedara, Inicio anunciaría
    para mañana un cargo ya hecho mientras «Cargos pendientes este mes» lo da por cobrado."""
    hoy = date(2026, 12, 29)
    _sub_db(*del_mes)
    _sub_db(*de_enero)
    repo.add_transaction("boursobank", del_mes[2], apunte, kind="gasto", when=hoy)
    assert repo.subscription_charges_due(None, hoy)[1] == []                  # la de diciembre está cobrada
    r = proximos.cargar(hoy)
    assert dias(r) == [(de_enero[0], date(2027, 1, 2))]                        # y aquí queda solo la de enero
    assert r["total_cents"] == de_enero[2]


def test_el_nombre_mas_largo_elige_antes_en_el_mismo_mes(empty_db):
    hoy = date(2026, 12, 16)
    _sub_db("Amazon", 17, 1299)
    _sub_db("Amazon Prime", 18, 699)
    repo.add_transaction("boursobank", 699, "AMAZON PRIME FR", kind="gasto", when=hoy)
    assert [s["name"] for s in repo.subscription_charges_due(None, hoy)[1]] == ["Amazon"]
    assert [f["title"] for f in proximos.cargar(hoy)["filas"]] == ["Amazon"]
    # con los dos cargos apuntados, cada uno encuentra el suyo
    repo.add_transaction("boursobank", 1299, "AMAZON MKTP", kind="gasto", when=hoy)
    assert repo.subscription_charges_due(None, hoy)[1] == [] and proximos.cargar(hoy)["filas"] == []


def test_lo_de_este_mes_coincide_siempre_con_los_cargos_del_mes(empty_db):
    """Nombres que se pisan, días de cobro a los dos lados del fin de mes y apuntes de cualquiera
    de ellos: las suscripciones de este mes que salen en Inicio son las de «Cargos pendientes»."""
    import random
    rng = random.Random(7)
    nombres = ["Apple", "Apple TV", "Prime", "Prime Video", "Tubo", "Tubo Premium", "Tubo"]
    for ronda in range(25):
        with db.connect() as con:
            con.execute("DELETE FROM subscriptions")
            con.execute("DELETE FROM transactions")
        hoy = date(2026, 12, rng.randint(24, 31))
        for nombre in nombres:
            _sub_db(nombre, rng.choice([28, 29, 30, 31, 1, 2, 3, 4]), rng.choice([500, 700]),
                    rng.choice(["Boursobank", "Revolut"]))
        for _ in range(rng.randint(0, 5)):
            repo.add_transaction(rng.choice(["boursobank", "revolut"]), rng.choice([500, 700]),
                                 rng.choice(nombres).upper() + " SAS", kind="gasto",
                                 when=hoy - timedelta(days=rng.randint(0, 6)))
        aqui = sorted(f["id"] for f in proximos.cargar(hoy)["filas"] if f["day"].month == 12)
        alli = sorted(s["id"] for s in repo.subscription_charges_due(None, hoy)[1])
        assert aqui == alli, (ronda, hoy)
        for cuenta in ("Boursobank", "Revolut"):            # y por cuenta, como lo pide el colchón
            una = sorted(s["id"] for s in repo.subscription_charges_due(cuenta, hoy)[1])
            assert una == sorted(f["id"] for f in proximos.cargar(hoy)["filas"]
                                 if f["day"].month == 12 and f["account"] == cuenta), (ronda, hoy, cuenta)


def test_un_saldo_del_banco_viejo_no_se_da_por_bueno(empty_db, monkeypatch):
    ahora = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(bank_sync, "_now", lambda: ahora)
    with db.connect() as con:
        cid = con.execute("INSERT INTO bank_connections (account_key, aspsp_name, aspsp_country, status)"
                          " VALUES ('revolut', 'Revolut', 'FR', 'conectada')").lastrowid
        con.execute("INSERT INTO bank_accounts (connection_id, uid, identification_hash, hucha_account,"
                    " balance_cents, balance_at) VALUES (?, 'u', 'h', 'revolut', 1000, ?)",
                    (cid, "2026-12-15T21:00:00+00:00"))
        con.execute("UPDATE accounts SET balance_cents = 1000 WHERE key = 'revolut'")
    _plan_db("Portatil", "Klarna", "Revolut", [(date(2026, 12, 17), 3000, 0)])
    assert proximos.saldos_conocidos() == {"revolut": 1000}
    assert proximos.cargar(date(2026, 12, 16))["saldos_cortos"][0]["falta_cents"] == 2000
    # justo en el límite de 3 días todavía vale; pasado, ya no se dice nada (ni «faltan» ni lo contrario)
    with db.connect() as con:
        con.execute("UPDATE bank_accounts SET balance_at = '2026-12-13T09:00:00+00:00'")
    assert proximos.saldos_conocidos() == {"revolut": 1000}
    with db.connect() as con:
        con.execute("UPDATE bank_accounts SET balance_at = '2026-11-20T09:00:00+00:00'")
    assert proximos.saldos_conocidos() == {}
    assert proximos.cargar(date(2026, 12, 16))["saldos_cortos"] == []
    # saldo reciente pero el permiso ha caducado o la conexión falla: tampoco
    for estado in ("caducada", "error"):
        with db.connect() as con:
            con.execute("UPDATE bank_accounts SET balance_at = '2026-12-16T08:00:00+00:00'")
            con.execute("UPDATE bank_connections SET status = ?", (estado,))
        assert proximos.saldos_conocidos() == {}, estado
    # una fecha ilegible no rompe nada
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET status = 'conectada'")
        con.execute("UPDATE bank_accounts SET balance_at = 'ayer'")
    assert proximos.saldos_conocidos() == {}


def test_saldos_conocidos(empty_db, monkeypatch):
    monkeypatch.setattr(bank_sync, "_now", lambda: datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc))
    assert proximos.saldos_conocidos() == {}                     # nadie ha puesto un saldo: no se adivina
    repo.set_balance("revolut", 1234)
    assert proximos.saldos_conocidos() == {"revolut": 1234}
    repo.set_setting("ajustes_saldo_boursobank", "2026-12-01T10:00:00")     # puesto a mano a cero
    assert proximos.saldos_conocidos() == {"revolut": 1234, "boursobank": 0}
    # Una cuenta cuyos movimientos trae el banco pero de la que no da saldo: el saldo a mano ya no se lleva
    with db.connect() as con:
        cid = con.execute("INSERT INTO bank_connections (account_key, aspsp_name, aspsp_country, status)"
                          " VALUES ('revolut', 'Revolut', 'FR', 'conectada')").lastrowid
        con.execute("INSERT INTO bank_accounts (connection_id, uid, identification_hash, hucha_account)"
                    " VALUES (?, 'u', 'h', 'revolut')", (cid,))
    assert proximos.saldos_conocidos() == {"boursobank": 0}
    with db.connect() as con:
        con.execute("UPDATE bank_accounts SET balance_cents = 1234, balance_at = '2026-12-16T08:00:00'")
    assert proximos.saldos_conocidos() == {"revolut": 1234, "boursobank": 0}


# ───────────────────────── Inicio y Ajustes ─────────────────────────

def test_inicio_ensena_la_seccion_encima_de_los_movimientos(client):
    hoy = date.today()
    manana = hoy + timedelta(days=1)
    _plan_db("Bici de prueba", "PayPal", "Revolut", [(hoy - timedelta(days=40), 4100, 1), (manana, 4200, 0),
                                                     (manana + timedelta(days=31), 4300, 0)])
    html = client.get("/").text
    assert html.count("Próximos pagos") == 1
    orden = [html.index(marca) for marca in ('aria-label="Acciones rápidas"', 'id="inicio-prox-titulo"',
                                             'id="inicio-mov-titulo"', 'id="inicio-reparto-titulo"',
                                             'id="inicio-cargos-titulo"')]
    assert orden == sorted(orden)
    seccion = html[html.index("Próximos pagos"):html.index("Últimos movimientos")]
    r = proximos.cargar(hoy)
    assert r["aviso_count"] >= 1 and f'{r["aviso_count"]} en los próximos 5 días' in seccion
    assert "Bici de prueba" in seccion and "Cuota 2 de 3 · PayPal · Revolut" in texto(seccion) and "Mañana" in seccion
    # la cuenta va en su propio trozo, que no se corta nunca: si no cabe al lado, baja de línea
    assert '<span class="truncate max-w-full">Cuota 2 de 3 · PayPal ·</span> <span class="shrink-0">Revolut</span>' in seccion
    assert re.search(r'class="[^"]*\bflex flex-wrap\b[^"]*">\s*<span class="truncate max-w-full">Cuota 2 de 3', seccion)
    # el aviso se ve: icono y «Mañana» en el color principal, «Mañana» en negrita (sin raya lateral)
    assert eur(4200) in seccion and '<span class="font-semibold">Mañana</span>' in seccion
    assert re.search(r'material-symbols-outlined text-primary"[^>]*>event_repeat<', seccion)
    assert "inicio-prox--" not in html
    assert "/aplazados#plan-" in seccion
    assert f"Total hasta el" in seccion and eur(r["total_cents"]) in seccion
    for g in r["grupos"]:
        assert g["title"] in seccion
    assert eur(4100) not in seccion and eur(4300) not in seccion        # la pagada y la de dentro de un mes, no


def test_inicio_avisa_de_saldo_corto_y_de_vencidas(empty_db):
    hoy = date.today()
    repo.set_balance("revolut", 1000)
    repo.set_balance("lep", 500000)
    _plan_db("Portatil", "Klarna", "Revolut", [(hoy - timedelta(days=3), 2000, 0), (hoy, 3000, 0)])
    with _cliente() as c:
        html = c.get("/").text
    seccion = html[html.index("Próximos pagos"):html.index("Últimos movimientos")]
    assert "En Revolut hay 10,00 € y en los próximos 5 días salen 30,00 €: faltan 20,00 €." in seccion
    assert "Vencidas" in seccion and "Vencida</span> hace 3 días" in seccion
    # lo vencido va en el mismo tono (aviso) que en /aplazados, adonde lleva la fila: no en rojo
    assert "text-error" not in seccion
    assert 'text-label-lg text-warning">Vencidas</h3>' in seccion
    assert re.search(r'material-symbols-outlined text-warning"[^>]*>event_repeat<', seccion)
    assert re.search(r'truncate tabular-nums text-warning">\s*<span class="font-semibold">Vencida</span>', seccion)
    assert "Hay 1 cuota vencida sin marcar como pagada (20,00 €), fuera del total." in seccion
    assert "Hoy</span>" in seccion and "1 en los próximos 5 días" in seccion
    # con saldo de sobra, ni una palabra
    repo.set_balance("revolut", 300000)
    with _cliente() as c:
        assert "faltan" not in c.get("/").text


def test_inicio_sin_pagos_cerca_y_app_vacia(empty_db):
    with _cliente() as c:
        html = c.get("/").text
        assert "Próximos pagos" not in html and "No tienes pagos" not in html       # app recién estrenada: nada
        repo.set_balance("lep", 100000)
        assert "Próximos pagos" not in c.get("/").text                               # sin suscripciones ni planes: nada
        lejos = date.today() + timedelta(days=40)
        _plan_db("Lavadora", "Cofidis", "Boursobank", [(lejos, 9900, 0)])
        html = c.get("/").text
    assert "Próximos pagos" in html and "No tienes pagos esta semana ni la que viene." in html
    assert f"El siguiente es Lavadora, el {proximos.fecha(lejos, date.today())}." in html
    assert "en los próximos" not in html


def test_inicio_dice_el_siguiente_aunque_lo_de_esta_semana_ya_este_cobrado(empty_db):
    hoy = date.today()
    repo.set_balance("lep", 100000)
    cobro = hoy + timedelta(days=2)
    _sub_db("Revista", cobro.day, 600)
    repo.add_transaction("boursobank", 600, "REVISTA SL", kind="gasto", when=hoy)
    r = proximos.cargar(hoy)
    assert r["filas"] == [] and r["siguiente"]["title"] == "Revista" and r["siguiente"]["day"] > cobro
    with _cliente() as c:
        html = c.get("/").text
    assert f"El siguiente es Revista, el {r['siguiente']['date_text']}." in html
    from app import assistant_actions as actions
    datos = actions.TOOLS["proximos_cargos"]["read"]({}, hoy)["proximos_pagos"]
    assert datos["siguiente_pago"] == {"nombre": "Revista", "fecha": r["siguiente"]["day"].isoformat()}


def test_inicio_suscripcion_sin_cambio_y_compartida(empty_db):
    hoy = date.today()
    repo.set_balance("lep", 100000)
    _sub_db("Rara de hoy", hoy.day, 9900, currency="XXX")
    _sub_db("Compartida de hoy", hoy.day, 1500, shared=1, received=1000)
    with _cliente() as c:
        html = c.get("/").text
    seccion = html[html.index("Próximos pagos"):html.index("Últimos movimientos")]
    assert "Sin cambio" in seccion and "Algún pago no tiene tipo de cambio" in seccion
    assert "5,00 €" in seccion and "te cobran 15,00 €" in seccion
    assert "De tus cuentas salen 15,00 €" in seccion
    assert 'href="/suscripciones"' in seccion


def test_inicio_un_neto_a_tu_favor_lleva_el_mismo_signo_en_fila_grupo_y_total(empty_db):
    hoy = date.today()
    repo.set_balance("lep", 100000)
    _sub_db("Muy compartida", hoy.day, 1000, shared=1, received=1500)        # te cobran 10 y recibes 15
    assert proximos.cargar(hoy)["total_cents"] == -500
    with _cliente() as c:
        html = c.get("/").text
    seccion = html[html.index("Próximos pagos"):html.index("Últimos movimientos")]
    assert "te cobran 10,00 €" in seccion
    assert seccion.count("+5,00 €") == 3 and "-5,00" not in seccion and "−5,00" not in seccion
    # con otra fila normal el total vuelve a ser positivo y se escribe sin signo
    _sub_db("Normal de hoy", hoy.day, 2000)
    with _cliente() as c:
        html = c.get("/").text
    seccion = html[html.index("Próximos pagos"):html.index("Últimos movimientos")]
    assert seccion.count("+5,00 €") == 1 and seccion.count("15,00 €") == 2 and "+15,00" not in seccion


def test_ajuste_del_aviso(client):
    assert repo.get_setting(proximos.AVISO_KEY) == "5"           # valor por defecto sembrado
    html = client.get("/ajustes").text
    assert "Avisos de pagos" in html and 'name="dias"' in html and 'action="/ajustes/avisos"' in html
    r = client.post("/ajustes/avisos", data={"dias": "3"}, follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    assert proximos.aviso_dias() == 3
    for malo in ("0", "15", "", "abc", "-2", "2.5", "1" * 400):
        r = client.post("/ajustes/avisos", data={"dias": malo})
        assert r.status_code == 422 and "entre 1 y 14" in r.text, malo
    assert proximos.aviso_dias() == 3
    # un valor estropeado en la base de datos no rompe Inicio: vuelve al de por defecto
    repo.set_setting(proximos.AVISO_KEY, "muchos")
    assert proximos.aviso_dias() == 5 and client.get("/").status_code == 200


def test_el_ajuste_cambia_lo_que_se_resalta(empty_db):
    hoy = date.today()
    repo.set_balance("lep", 100000)
    _plan_db("Cerca", "Klarna", "Revolut", [(hoy + timedelta(days=1), 1000, 0)])
    _plan_db("Menos cerca", "Klarna", "Revolut", [(hoy + timedelta(days=7), 1000, 0)])
    assert proximos.cargar(hoy)["aviso_count"] == 1
    repo.set_setting(proximos.AVISO_KEY, 7)
    r = proximos.cargar(hoy)
    assert r["aviso_count"] == 2
    with _cliente() as c:
        assert "2 en los próximos 7 días" in c.get("/").text
    repo.set_setting(proximos.AVISO_KEY, 1)
    with _cliente() as c:
        assert "1 hoy o mañana" in c.get("/").text


# ───────────────────────── asistente ─────────────────────────

def test_el_asistente_recibe_la_misma_ventana(empty_db):
    from app import assistant_actions as actions
    hoy = date(2026, 12, 29)
    _sub_db("Enero", 4, 2000, "Revolut")
    _plan_db("Sofa", "Klarna", "Revolut", [(date(2026, 12, 1), 5000, 0), (date(2026, 12, 30), 5000, 0)])
    datos = actions.TOOLS["proximos_cargos"]["read"]({}, hoy)
    p = datos["proximos_pagos"]
    assert (p["desde"], p["hasta"], p["fin_de_esta_semana"]) == ("2026-12-29", "2027-01-10", "2027-01-03")
    assert [(x["nombre"], x["fecha"], x["cuando"]) for x in p["pagos"]] == [
        ("Sofa", "2026-12-30", "mañana"), ("Enero", "2027-01-04", "en 6 días")]
    assert p["pagos"][0] | {} == {"nombre": "Sofa", "tipo": "cuota", "fecha": "2026-12-30", "cuando": "mañana",
                                  "cuenta": "revolut", "importe_neto": "50.00", "cargo_en_cuenta": "50.00",
                                  "cuota": 2, "de": 2, "con": "Klarna", "dentro_del_aviso": True}
    assert p["total_neto"] == "70.00" and p["aviso_dias"] == 5 and p["pagos_dentro_del_aviso"] == 1
    assert [x["fecha"] for x in p["cuotas_vencidas_sin_pagar"]] == ["2026-12-01"]
    # lo de siempre sigue ahí, y la nota dice qué ventana es cada cosa
    assert datos["mes"] == "2026-12" and datos["total_pendiente_este_mes"] == "100.00"
    assert "domingo de la semana que viene" in datos["nota"] and "mes natural" in datos["nota"]
    assert "domingo de la semana que viene" in actions.TOOLS["proximos_cargos"]["description"]
