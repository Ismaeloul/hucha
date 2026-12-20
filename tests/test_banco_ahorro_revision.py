"""Lo que encontró la revisión del ahorro con el banco (y su arreglo): corregir un «Sacado del
LEP» desde la hoja, no contar dos veces una aportación que el banco ya trajo, una fila del banco
responde por UNA sola retirada, dos bancos cuyo id empieza igual (como los reales), apellidos
sueltos que no son el dueño. Todos los nombres, textos e importes son inventados."""
import pytest

from tests.test_banco_ahorro import (A_LIBRETA, B, BH, DE_LIBRETA, DUENO, RELEVE, by_ref, connect, edit, rules,
                                     set_by_hand)
from tests.test_banco_fake import account, balance, days_ago, eb, tx, web  # noqa: F401
from tests.test_banco_sync import R, backdate, link, snapshot, table, txs


# ───────────────────────── corregir desde la hoja un abono que no venía de la libreta ─────────────────────────

def test_un_sacado_del_lep_que_pasa_a_ingreso_desde_la_hoja_vuelve_a_la_cuenta_del_banco(eb, web):
    from app import bank_sync, repo
    connect(eb, [tx("nuevo", "10.00", days_ago(1), debit=False, remit=[DE_LIBRETA]),
                 tx("viejo", "25.00", days_ago(30), debit=False, remit=[DE_LIBRETA])])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert balance("lep") == 500000 - 1000 and by["nuevo"]["account_key"] == "lep"
    # La hoja propone la cuenta de la fila (el LEP): el dueño solo cambia el tipo.
    page = web.get(f"/movimientos/{by['nuevo']['id']}").text
    assert 'value="lep"' in page
    r = edit(web, by["nuevo"], "ingreso", account="lep")
    assert r.status_code in (200, 303)
    t = by_ref()["nuevo"]
    assert (t["kind"], t["account_key"], t["amount_cents"], t["counterpart_key"]) == ("ingreso", "boursobank", 1000, None)
    assert balance("lep") == 500000 and balance("boursobank") == 10000        # como antes de esa fila
    assert repo.savings_flow(days_ago(40), days_ago(0))["out_cents"] == 2500  # solo queda la antigua
    # Y ofrece hacer lo mismo con los demás abonos «desde la libreta».
    assert r.status_code == 200 and "data-aprender" in r.text
    # La antigua (anterior a poner el saldo) también vuelve al banco, sin tocar la libreta.
    edit(web, by["viejo"], "ingreso", account="lep")
    t = by_ref()["viejo"]
    assert (t["kind"], t["account_key"], t["amount_cents"]) == ("ingreso", "boursobank", 2500) and balance("lep") == 500000
    # Repasar las reglas o volver a sincronizar no lo deshace.
    before = snapshot()
    assert bank_sync.reclassify()["changed"] == 0 and bank_sync.sync("boursobank")["new"] == 0
    assert snapshot()[1] == before[1] and by_ref()["nuevo"]["kind"] == "ingreso"


def test_la_hoja_avisa_si_se_cierra_sin_contestar_a_la_oferta(eb, web):
    from app import bank_sync
    ines = ["VIR INST INES VIDAL", "Virement depuis BoursoBank"]
    connect(eb, [tx("i1", "40.00", days_ago(9), remit=ines), tx("i2", "45.00", days_ago(2), remit=ines)])
    bank_sync.sync("boursobank", first=True)
    r = edit(web, by_ref()["i2"], "traspaso", destino="revolut")
    assert r.status_code == 200 and "data-aprender" in r.text
    # El cambio ya está guardado: al cerrar la hoja sin responder se repinta lo de debajo y se dice.
    assert "Hucha.onLeave" in r.text and "Hucha.refresh()" in r.text and "Cambios guardados" in r.text
    assert "Pasará a ser traspaso a Revolut" in r.text                        # uno solo: singular


@pytest.mark.parametrize("kind, other, debit, uno, varios", [
    ("traspaso", "lep", True, "traspaso al LEP", "traspasos al LEP"),
    ("traspaso", "lep", False, "traspaso desde el LEP", "traspasos desde el LEP"),
    ("traspaso", "livret_a", True, "traspaso al Livret A", "traspasos al Livret A"),
    ("traspaso", "revolut", True, "traspaso a Revolut", "traspasos a Revolut"),
    ("traspaso", "boursobank", False, "traspaso desde Boursobank", "traspasos desde Boursobank"),
    ("traspaso", None, True, "traspaso con otra cuenta tuya", "traspasos con otra cuenta tuya"),
    ("gasto", None, True, "gasto", "gastos"),
    ("ingreso", None, False, "ingreso", "ingresos"),
])
def test_textos_de_lo_aprendido_con_articulo_y_plural(kind, other, debit, uno, varios):
    from app import bank_sync
    assert bank_sync._kind_text(kind, other, debit) == uno
    assert bank_sync._kind_text(kind, other, debit, plural=True) == varios


# ───────────────────────── una aportación que el banco ya trajo ─────────────────────────

def test_una_aportacion_apuntada_despues_de_que_el_banco_la_trajera_no_cuenta_dos_veces(eb, web):
    from app import bank_sync, repo
    from app import assistant_actions as actions
    connect(eb, [tx("apo", "200.00", days_ago(1), remit=[A_LIBRETA])])
    bank_sync.sync("boursobank", first=True)
    bank = by_ref()["apo"]
    assert balance("lep") == 500000 + 20000 and len(txs()) == 1
    flow = repo.savings_flow(days_ago(10), days_ago(0))
    assert flow["in_cents"] == 20000

    # El asistente: la tarjeta ni se propone, y dice por qué.
    with pytest.raises(actions.ToolError, match="El banco ya ha traído ese traspaso"):
        actions.propose("proponer_aportacion_ahorro", {"importe": "200.00", "libreta": "lep"})
    with pytest.raises(actions.ToolError, match="El banco ya ha traído ese traspaso"):
        actions.propose("proponer_movimiento", {"tipo": "traspaso", "cuenta": "boursobank", "cuenta_destino": "lep",
                                                "importe": "200.00", "descripcion": "Ahorro"})
    assert table("assistant_proposals") == []

    # El formulario de Ahorro: no crea otra fila y lo dice.
    token = web.get("/ahorro/aportacion/nueva").text.split('name="token" value="')[1].split('"')[0]
    r = web.post("/ahorro/aportacion/nueva", data={"amount": "200,00", "to": "lep", "date": days_ago(0), "token": token},
                 follow_redirects=False)
    assert r.status_code == 303 and "ya+hab%C3%ADa+tra%C3%ADdo" in r.headers["location"]
    assert len(txs()) == 1 and balance("lep") == 520000 and balance("boursobank") == 10000
    assert repo.savings_flow(days_ago(10), days_ago(0)) == flow
    assert repo.reparto()["savings"]["in_cents"] in (0, 20000)                # nunca 40000
    assert by_ref()["apo"]["bank_claim"] == "traspaso"

    # Esa fila ya responde por un apunte: una SEGUNDA aportación igual sí es otra (dinero nuevo).
    assert repo.bank_twin("boursobank", "lep", 20000, days_ago(0)) is None
    other = repo.add_transfer("boursobank", "lep", 20000, when=days_ago(0), description="Ahorro del mes")
    assert other != bank["id"] and len(txs()) == 2 and balance("lep") == 540000
    # Y cuando el banco traiga esa segunda, se casa con la apuntada a mano (una sola fila).
    eb.transactions[B] = eb.transactions[B] + [tx("apo2", "200.00", days_ago(0), remit=[A_LIBRETA])]
    bank_sync.sync("boursobank")
    assert len(txs()) == 2 and balance("lep") == 540000
    # Otro importe, u otra libreta, no es el mismo dinero.
    assert repo.bank_twin("boursobank", "lep", 20001, days_ago(0)) is None
    assert repo.bank_twin("boursobank", "livret_a", 20000, days_ago(0)) is None


def test_aportacion_en_dos_partes_todo_o_nada(empty_db, monkeypatch):
    from app import repo
    from app import assistant_actions as actions
    repo.set_balance("boursobank", 100000)
    repo.set_balance("lep", 999000)                                           # le caben 10 €
    p = actions.propose("proponer_aportacion_ahorro", {"importe": "50.00", "nota": "Paga extra de prueba"})
    assert "Nota: Paga extra de prueba" in p["lines"]                         # lo que se guarda, a la vista
    real, calls = repo.add_transfer, []

    def falla_la_segunda(*args, **kw):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("fallo inventado")
        return real(*args, **kw)
    monkeypatch.setattr(repo, "add_transfer", falla_la_segunda)
    ok, _text = actions.confirm(p["id"])
    assert not ok and len(calls) == 2
    assert repo.transactions() == [] and repo.account("lep")["balance_cents"] == 999000
    assert repo.account("boursobank")["balance_cents"] == 100000


# ───────────────────────── una fila del banco, una retirada ─────────────────────────

def test_una_fila_del_banco_responde_por_una_sola_retirada(eb):
    from app import bank_sync, repo
    connect(eb, [tx("ret", "10.00", days_ago(1), debit=False, remit=[DE_LIBRETA])])
    bank_sync.sync("boursobank", first=True)
    assert balance("lep") == 500000 - 1000 and len(txs()) == 1
    w1 = repo.add_withdrawal("lep", 1000, "Dentista", when=days_ago(1))
    assert len(txs()) == 1 and balance("lep") == 499000                       # es el mismo dinero
    assert by_ref()["ret"]["bank_claim"] == f"retirada:{w1}"
    # La segunda retirada igual ya no se apoya en esa fila: crea su traspaso y baja el saldo.
    w2 = repo.add_withdrawal("lep", 1000, "Gafas", when=days_ago(0))
    assert len(txs()) == 2 and balance("lep") == 498000
    assert repo.savings_flow(days_ago(10), days_ago(0))["out_cents"] == 2000
    assert sum(w["amount_cents"] for w in repo.withdrawals()) == 2000
    # El importe y el día de la primera son los del banco: no se cambian aquí; el motivo sí.
    with pytest.raises(ValueError) as exc:
        repo.update_withdrawal(w1, amount_cents=2500)
    assert str(exc.value) == repo.BANK_WITHDRAWAL_EDIT
    assert repo.update_withdrawal(w1, reason="Dentista, la muela") and repo.withdrawal(w1)["amount_cents"] == 1000
    # La segunda (con traspaso propio) se cambia como siempre.
    assert repo.update_withdrawal(w2, amount_cents=1500) and balance("lep") == 497500
    # Borrar la retirada deja la fila del banco (ese dinero se movió) y la suelta.
    assert repo.delete_withdrawal(w1)
    assert by_ref()["ret"]["bank_claim"] is None and balance("lep") == 497500 and len(txs()) == 2
    # Otra vez enlazada; ahora se borra la fila del banco: la retirada se va con ella.
    w3 = repo.add_withdrawal("lep", 1000, "Dentista", when=days_ago(1))
    assert by_ref()["ret"]["bank_claim"] == f"retirada:{w3}"
    repo.delete_transaction(by_ref()["ret"]["id"])
    assert repo.withdrawal(w3) is None and balance("lep") == 498500
    assert [w["id"] for w in repo.withdrawals()] == [w2]


def test_la_fila_del_banco_deja_de_ser_retirada_y_la_retirada_se_va(eb, web):
    from app import bank_sync, repo
    connect(eb, [tx("ret", "10.00", days_ago(1), debit=False, remit=[DE_LIBRETA])])
    bank_sync.sync("boursobank", first=True)
    wd = repo.add_withdrawal("lep", 1000, "Dentista", when=days_ago(1))
    edit(web, by_ref()["ret"], "ingreso", account="lep")                      # «no venía de mi libreta»
    t = by_ref()["ret"]
    assert (t["kind"], t["account_key"], t["bank_claim"]) == ("ingreso", "boursobank", None)
    assert repo.withdrawal(wd) is None and balance("lep") == 500000


# ───────────────────────── la tarjeta de débito diferido en positivo ─────────────────────────

def test_el_abono_de_la_tarjeta_diferida_resta_del_gasto(eb):
    from app import bank_sync, repo
    connect(eb, [tx("cargo", "120.00", days_ago(3), remit=[RELEVE]),
                 tx("abono", "20.00", days_ago(2), debit=False, remit=[RELEVE])])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert (by["cargo"]["kind"], by["abono"]["kind"]) == ("gasto", "reembolso")
    assert by["abono"]["description"] == "Abono de la tarjeta de débito diferido"
    assert repo.spend_total(days_ago(5), days_ago(0)) == 10000


# ───────────────────────── apellidos sueltos no son el dueño ─────────────────────────

def holder(name):
    from app import bank_sync
    tokens = bank_sync._name_tokens(name)
    h = bank_sync.Holder(tokens)
    h.order = tuple(tokens)
    return h


def test_los_apellidos_solos_no_son_el_dueno_aunque_un_banco_los_de_con_la_inicial():
    from app import bank_sync
    solo = [holder(DUENO)]
    dos = [holder(DUENO), holder("MARTIN FERRER SOTO L")]
    for holders in (solo, dos):
        assert not bank_sync.is_self("MARTIN FERRER SOTO", holders)           # los comparte la familia
        assert not bank_sync.is_self("MARTIN FERRER", holders)
        assert not bank_sync.is_self("HUGO MARTIN FERRER SOTO", holders)
        assert bank_sync.is_self(DUENO, holders)
        assert bank_sync.is_self("Lucas Martin", holders) and bank_sync.is_self("LUCAS MARTIN FERRER", holders)
    assert bank_sync.is_self("MARTIN FERRER SOTO L", dos)                     # el nombre entero de ese banco
    c = bank_sync.classify(True, "", "VIR INST MARTIN FERRER SOTO | Virement depuis BoursoBank", "", "boursobank", dos)
    assert (c["kind"], c["rule"]) == ("gasto", "normal")
    c = bank_sync.classify(False, "", "VIR INST MARTIN FERRER", "", "boursobank", dos)
    assert c["kind"] == "ingreso"


# ───────────────────────── dos bancos cuyo id empieza igual (como los reales) ─────────────────────────

# Los dos identification_hash comparten los 16 primeros caracteres: todos los `eb:` llevan el mismo trozo.
BX = account(B, "hashcompartido00aaaa-bourso", DUENO, "CACC", "FR7612345678901234567894321")
RX = account(R, "hashcompartido00bbbb-revolut", DUENO, "CACC", "LT121000011101001000")


def dos_bancos(eb, bourso, revolut):
    from app import bank_sync
    set_by_hand("lep", 500000, 5)
    eb.transactions[B], eb.transactions[R] = bourso, revolut
    eb.set_balance(B, "100.00")
    eb.set_balance(R, "40.00")
    link("boursobank", accounts=[BX])
    link("revolut", accounts=[RX])
    backdate("boursobank")
    backdate("revolut")
    assert bank_sync.hash16(BX["identification_hash"]) == bank_sync.hash16(RX["identification_hash"])
    assert bank_sync.sync("boursobank", first=True)["ok"] and bank_sync.sync("revolut", first=True)["ok"]


def test_aprender_desde_una_fila_de_revolut_con_ids_que_empiezan_igual(eb, web):
    from app import bank_sync
    dos_bancos(eb,
               [tx("b-ines", "15.00", days_ago(3), debit=False, remit=["VIR INST INES VIDAL"]),
                tx("b-paga", "33.00", days_ago(6), remit=["VIR INST INES VIDAL", "Virement depuis BoursoBank"])],
               [tx(f"r{n}", f"{20 + n}.00", days_ago(10 - n), name="Ines Vidal", remit=["To Ines Vidal"]) for n in range(4)])
    by = by_ref()
    assert [by[f"r{n}"]["account_key"] for n in range(4)] == ["revolut"] * 4
    assert all(by[f"r{n}"]["kind"] == "gasto" for n in range(4))
    before = snapshot()
    # Desde una fila de REVOLUT: ofrece los otros 3 de Revolut y el cargo a esa persona en Boursobank.
    r = edit(web, by["r3"], "traspaso", account="revolut", destino="lep")
    assert r.status_code == 200 and "los otros 4 movimientos de «Ines Vidal»" in r.text
    assert "traspasos al LEP" in r.text
    web.post(f"/movimientos/{by['r3']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    by = by_ref()
    assert all(by[f"r{n}"]["transfer_label"] == "Revolut → LEP" for n in range(4))
    # La regla es de un CARGO (sale dinero del banco que dio la fila), con el LEP al otro lado:
    # nunca «un abono que viene de Revolut».
    (rule,) = rules()
    assert (rule["party"], rule["debit"], rule["kind"], rule["other_account"]) == ("ines vidal", 1, "traspaso", "lep")
    # El abono de esa persona en Boursobank sigue siendo un ingreso; su cargo allí también cambia
    # (misma persona, mismo sentido), con Boursobank como origen.
    assert (by["b-ines"]["kind"], by["b-ines"]["account_key"]) == ("ingreso", "boursobank")
    assert by["b-paga"]["transfer_label"] == "Boursobank → LEP"
    # Lo siguiente de Revolut entra ya así; repasar las reglas no cambia nada.
    eb.transactions[R] = eb.transactions[R] + [tx("r9", "9.00", days_ago(0), name="Ines Vidal", remit=["To Ines Vidal"])]
    assert bank_sync.sync("revolut")["new"] == 1 and by_ref()["r9"]["transfer_label"] == "Revolut → LEP"
    learned = snapshot()
    assert bank_sync.reclassify()["changed"] == 0 and snapshot() == learned
    # Deshacer devuelve lo cambiado por el «sí» a como estaba.
    web.post(f"/movimientos/{by['r0']['id']}/aprender/deshacer", follow_redirects=False)
    assert rules() == []
    after = {t["id"]: t for t in snapshot()[0]}
    for old in before[0]:
        if old["id"] == by["r3"]["id"]:
            continue                                                          # esa la cambió el dueño a mano
        assert (after[old["id"]]["kind"], after[old["id"]]["account_id"], after[old["id"]]["counterpart_account_id"]) \
            == (old["kind"], old["account_id"], old["counterpart_account_id"])


def test_los_pendientes_y_la_ultima_fecha_son_de_cada_banco_aunque_el_id_empiece_igual(eb):
    from app import bank_sync, db
    dos_bancos(eb,
               [tx("b1", "10.00", days_ago(1), name="Panaderia Inventada"),
                tx("b-pend", "7.00", days_ago(0), name="Kiosco Inventado", status="PDNG")],
               [tx("r1", "3.00", days_ago(9), name="Cafe Inventado"),
                tx("r-pend", "4.00", days_ago(0), name="Bar Inventado", status="PDNG")])
    pend = lambda: sorted(t["account_key"] for t in txs() if t["pending"])       # noqa: E731
    assert pend() == ["boursobank", "revolut"]                                # el segundo no borró los del primero
    for key in ("boursobank", "revolut", "boursobank"):
        assert bank_sync.sync(key)["ok"]
        assert pend() == ["boursobank", "revolut"]
    with db.connect() as con:
        ident = bank_sync.hash16(BX["identification_hash"])
        assert bank_sync._latest_imported(con, ident, "revolut").isoformat() == days_ago(9)
        assert bank_sync._latest_imported(con, ident, "boursobank").isoformat() == days_ago(1)


# ───────────────────────── un importe largo no se corta en la tarjeta del mes ─────────────────────────

def test_un_importe_largo_baja_de_tamano_en_vez_de_cortarse(web):  # noqa: F811
    from datetime import date
    from app import repo
    repo.set_balance("boursobank", 0)
    repo.add_transaction("boursobank", 1234567, "Ingreso inventado", date.today(), "ingreso")
    repo.add_transaction("boursobank", 4200, "Compra inventada", date.today(), "gasto")
    page = web.get("/movimientos?cuenta=boursobank").text
    largo = page.split("+12.345,67", 1)[0].rsplit("<span", 1)[1]
    assert "text-title-md" in largo and "text-headline-md" not in largo
    corto = page.split(">42,00", 1)[0].rsplit("<span", 1)[1]
    assert "text-headline-md" in corto


def test_retirada_apuntada_a_mano_antes_de_que_el_banco_la_asiente_no_resta_dos_veces(eb):
    """El dueño apunta la retirada el día que la hace; el banco la asienta al día siguiente."""
    from app import bank_sync, repo
    connect(eb, [])
    bank_sync.sync("boursobank", first=True)
    w = repo.add_withdrawal("lep", 1000, "Prueba", when=days_ago(1))
    assert balance("lep") == 499000 and len(txs()) == 1
    eb.transactions[B] = [tx("ret", "10.00", days_ago(0), debit=False, remit=[DE_LIBRETA])]
    bank_sync.sync("boursobank")
    assert balance("lep") == 499000                                           # una sola vez
    assert len(txs()) == 1 and repo.withdrawal(w) is not None
    bank_sync.sync("boursobank")
    assert balance("lep") == 499000 and len(txs()) == 1
