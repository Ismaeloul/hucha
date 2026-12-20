"""Boursobank y la libreta de ahorro que el banco no enseña (LEP / Livret A): reglas de
clasificación, saldo llevado a mano, lo aportado y retirado, la reclasificación de lo que dejó
la versión anterior y «aprender» de lo que el dueño decide para una otra parte.
Todos los nombres, textos e importes son inventados (con la forma de los que da el banco)."""
from datetime import datetime, timedelta

import pytest

from tests.test_banco_fake import account, balance, days_ago, eb, tx, web  # noqa: F401
from tests.test_banco_sync import B, backdate, link, snapshot, table, txs

DUENO = "LUCAS MARTIN FERRER SOTO"
FAMILIAR = "HUGO MARTIN FERRER SOTO"
BH = account(B, "hashbourso0000001aaaa", DUENO, "CACC", "FR7612345678901234567894321")
H = [frozenset("lucas martin ferrer soto".split())]
DE_LIBRETA = "VIR Virement depuis LIVRET D'EPARGNE"
A_LIBRETA = "VIR Virement depuis BoursoBank"
RELEVE = "Relevé différé Carte 4810********1234"
LIQUIDACION = "Liquidación de la tarjeta de débito diferido"


def cls(debit, raw, party="", key="boursobank", savings="lep", code=""):
    from app import bank_sync
    c = bank_sync.classify(debit, party, raw, code, key, H, savings=savings)
    return c["kind"], c["description"], c["own"], c["target"], c["rule"]


def set_by_hand(key, cents, days):
    """Como si el dueño hubiera puesto ese saldo a mano en Ajustes hace `days` días."""
    from app import repo
    repo.set_balance(key, cents)
    repo.set_setting(f"ajustes_saldo_{key}",
                     (datetime.now() - timedelta(days=days)).replace(microsecond=0).isoformat())


def connect(eb, rows, lep=500000, days=5):
    set_by_hand("lep", lep, days)
    eb.transactions[B] = rows
    eb.set_balance(B, "100.00")
    link(accounts=[BH])
    backdate()


def by_ref():
    return {t["external_id"].split(":")[-1]: t for t in txs() if t["external_id"]}


# ───────────────────────── clasificación (función pura) ─────────────────────────

@pytest.mark.parametrize("debit, raw, savings, expected", [
    # (a) dinero que vuelve de la libreta
    (False, DE_LIBRETA, "lep", ("traspaso", "Sacado del LEP", "entra", "lep", "de_libreta")),
    (False, DE_LIBRETA + " | POPULAIRE | " + DUENO, "lep", ("traspaso", "Sacado del LEP", "entra", "lep", "de_libreta")),
    (False, "VIR Virement depuis LIVRET A", "lep", ("traspaso", "Sacado del Livret A", "entra", "livret_a", "de_libreta")),
    (False, DE_LIBRETA, "livret_a", ("traspaso", "Sacado del Livret A", "entra", "livret_a", "de_libreta")),
    (False, DE_LIBRETA + " | POPULAIRE", "livret_a", ("traspaso", "Sacado del LEP", "entra", "lep", "de_libreta")),
    (False, DE_LIBRETA, "cualquier cosa", ("traspaso", "Sacado del LEP", "entra", "lep", "de_libreta")),
    # (b) sale de la cuenta sin decir a quién: va a la libreta
    (True, A_LIBRETA, "lep", ("traspaso", "Guardado en el LEP", "sale", "lep", "a_libreta")),
    (True, "VIR Virement depuis Boursobank", "lep", ("traspaso", "Guardado en el LEP", "sale", "lep", "a_libreta")),
    (True, A_LIBRETA, "livret_a", ("traspaso", "Guardado en el Livret A", "sale", "livret_a", "a_libreta")),
    # (c) la tarjeta de débito diferido: sigue siendo gasto, con un nombre claro
    (True, RELEVE, "lep", ("gasto", LIQUIDACION, None, None, "liquidacion")),
    (False, RELEVE, "lep", ("reembolso", "Abono de la tarjeta de débito diferido", None, None, "liquidacion")),
])
def test_reglas_de_la_libreta_y_la_tarjeta(debit, raw, savings, expected):
    assert cls(debit, raw, savings=savings) == expected


def test_la_regla_de_la_salida_es_estricta():
    # Con el nombre de alguien NO es la libreta: al propio dueño (su otro banco) o a una persona.
    kind, _d, own, target, rule = cls(True, "VIR INST LUCAS MARTIN FERRER SO | Virement depuis BoursoBank")
    assert (kind, own, target, rule) == ("traspaso", "sale", None, "propio")
    assert cls(True, "VIR INST INES VIDAL | Virement depuis BoursoBank")[::4] == ("gasto", "normal")
    assert cls(True, A_LIBRETA, party="Ines Vidal")[0] == "gasto"
    assert cls(True, "VIR Virement depuis CB de Lucas")[0] == "gasto"
    assert cls(True, A_LIBRETA + " | Regalo")[0] == "gasto"                 # lleva algo más: no es el texto genérico
    # El mismo texto en una ENTRADA no es un envío a la libreta, y en otro banco no es nada de esto.
    assert cls(False, A_LIBRETA)[0] == "ingreso"
    assert cls(True, A_LIBRETA, key="revolut")[0] == "gasto"
    assert cls(False, DE_LIBRETA, key="revolut")[0] == "ingreso"
    # Un familiar con los mismos apellidos sigue sin ser el dueño.
    assert cls(True, f"VIR INST {FAMILIAR} | Virement depuis BoursoBank")[::4] == ("gasto", "normal")


# ───────────────────────── importación y saldo de la libreta ─────────────────────────

def rows_mixed():
    return [
        tx("ret-vieja", "300.00", days_ago(30), debit=False, remit=[DE_LIBRETA]),
        tx("apo-vieja", "800.00", days_ago(20), remit=[A_LIBRETA]),
        tx("ret-mismo-dia", "50.00", days_ago(5), debit=False, remit=[DE_LIBRETA]),
        tx("apo-nueva", "200.00", days_ago(2), remit=["VIR Virement depuis Boursobank"]),
        tx("ret-nueva", "10.00", days_ago(1), debit=False, remit=[DE_LIBRETA, "POPULAIRE", DUENO]),
        tx("a-ines", "40.00", days_ago(1), remit=["VIR INST INES VIDAL", "Virement depuis BoursoBank"]),
        tx("tarjeta", "120.00", days_ago(3), remit=[RELEVE]),
    ]


def test_importacion_reconoce_la_libreta_y_mueve_su_saldo_solo_despues_de_ponerlo(eb):
    from app import bank_sync, repo
    connect(eb, rows_mixed())
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["new"] == 7 and report["transfers"] == 5
    assert report["manual_adjusted"] == 2 and report["review"] == 1
    by = by_ref()
    for ref in ("apo-vieja", "apo-nueva"):
        t = by[ref]
        assert (t["kind"], t["transfer_label"], t["description"]) == ("traspaso", "Boursobank → LEP", "Guardado en el LEP")
    for ref in ("ret-vieja", "ret-mismo-dia", "ret-nueva"):
        t = by[ref]
        assert (t["kind"], t["transfer_label"], t["description"]) == ("traspaso", "LEP → Boursobank", "Sacado del LEP")
        assert t["amount_cents"] < 0
    assert (by["a-ines"]["kind"], by["tarjeta"]["kind"], by["tarjeta"]["description"]) == ("gasto", "gasto", LIQUIDACION)
    # Lo anterior al día en que se puso el saldo ya estaba dentro; lo posterior lo mueve; lo del
    # mismo día se pregunta. Boursobank: el saldo que dice el banco.
    assert balance("lep") == 500000 + 20000 - 1000 and balance("boursobank") == 10000
    assert [by[r]["balance_applied"] for r in ("ret-vieja", "apo-vieja", "ret-mismo-dia", "apo-nueva", "ret-nueva")] \
        == [0, 0, -1, 2, 1]
    assert [r["delta_cents"] for r in bank_sync.pending_reviews()] == [-5000]
    before = snapshot()
    for first in (False, True, False):
        again = bank_sync.sync("boursobank", first=first)
        assert again["ok"] and again["new"] == 0 and again["manual_adjusted"] == 0
    assert snapshot() == before                       # una sola vez por fila
    # Borrar una fila deshace exactamente lo que sumó.
    repo.delete_transaction(by["ret-nueva"]["id"])
    assert balance("lep") == 500000 + 20000


def test_un_pendiente_no_mueve_el_saldo_hasta_que_se_asienta_y_entonces_una_vez(eb):
    from app import bank_sync
    text = [DE_LIBRETA, "POPULAIRE", DUENO]
    connect(eb, [tx(None, "10.00", days_ago(0), debit=False, remit=text, status="PDNG")], days=2)
    assert bank_sync.sync("boursobank", first=True)["pending"] == 1
    (pend,) = txs()
    assert pend["pending"] and pend["kind"] == "ingreso" and balance("lep") == 500000
    bank_sync.sync("boursobank")
    assert balance("lep") == 500000 and len(txs()) == 1
    eb.transactions[B] = [tx("ya", "10.00", days_ago(0), debit=False, remit=text)]
    report = bank_sync.sync("boursobank")
    assert (report["new"], report["pending"], report["manual_adjusted"]) == (1, 0, 1)
    (row,) = txs()
    assert (row["kind"], row["transfer_label"], row["pending"]) == ("traspaso", "LEP → Boursobank", False)
    assert balance("lep") == 500000 - 1000
    for _ in range(2):
        bank_sync.sync("boursobank")
    assert balance("lep") == 500000 - 1000 and len(txs()) == 1


def test_la_libreta_por_defecto_se_elige_en_un_ajuste(eb):
    from app import bank_sync, repo
    assert bank_sync.savings_default() == "lep"
    repo.set_setting(bank_sync.SAVINGS_KEY, "livret_a")
    set_by_hand("livret_a", 100000, 5)
    connect(eb, [tx("apo", "200.00", days_ago(2), remit=[A_LIBRETA]),
                 tx("ret", "30.00", days_ago(1), debit=False, remit=[DE_LIBRETA, "POPULAIRE"])])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert (by["apo"]["transfer_label"], by["ret"]["transfer_label"]) == ("Boursobank → Livret A", "LEP → Boursobank")
    assert (balance("livret_a"), balance("lep")) == (120000, 500000 - 3000)
    repo.set_setting(bank_sync.SAVINGS_KEY, "otra cosa")
    assert bank_sync.savings_default() == "lep"


# ───────────────────────── lo que dejó la versión anterior ─────────────────────────

def old_version(monkeypatch):
    """Las reglas de antes: ni libreta ni tarjeta de débito diferido."""
    import re
    from app import bank_sync
    never = re.compile(r"(?!)")
    monkeypatch.setattr(bank_sync, "_RE_FROM_SAVINGS", never)
    monkeypatch.setattr(bank_sync, "_RE_SETTLEMENT", never)
    monkeypatch.setattr(bank_sync, "_TO_SAVINGS_TEXTS", ())


def test_reclasificacion_de_lo_ya_importado(eb, monkeypatch):
    from app import bank_sync, categorizer, repo
    with monkeypatch.context() as old:
        old_version(old)
        connect(eb, rows_mixed() + [
            tx("ret-editada", "70.00", days_ago(25), debit=False, remit=[DE_LIBRETA]),
            tx("apo-con-categoria", "60.00", days_ago(24), remit=[A_LIBRETA]),
            tx("ret-posterior", "25.00", days_ago(1), debit=False, remit=[DE_LIBRETA])])
        assert bank_sync.sync("boursobank", first=True)["ok"]
    repo.set_setting(bank_sync.RULES_KEY, 1)
    by = by_ref()
    # Así lo dejaba la versión anterior: ingresos y gastos (la fila con el nombre del titular ya
    # era un traspaso desde el LEP y ya movió su saldo).
    assert [by[r]["kind"] for r in ("ret-vieja", "apo-vieja", "ret-mismo-dia", "apo-nueva", "tarjeta")] \
        == ["ingreso", "gasto", "ingreso", "gasto", "gasto"]
    assert by["ret-nueva"]["transfer_label"] == "LEP → Boursobank" and balance("lep") == 500000 - 1000
    repo.update_transaction(by["ret-editada"]["id"], description="Regalo de la abuela")     # el dueño la tocó
    repo.update_transaction(by["apo-con-categoria"]["id"], category="hogar")
    categorizer.mark_manual(by["apo-con-categoria"]["id"])
    n, total = len(txs()), sum(abs(t["amount_cents"]) for t in txs())

    dry = bank_sync.reclassify(dry_run=True)
    assert dry["changed"] == 6 and balance("lep") == 500000 - 1000 and not bank_sync.backup_path().exists()
    stats = bank_sync.reclassify_if_needed()
    assert stats["changed"] == 6 and stats["kept"] == 3      # las dos que tocó el dueño y la que ya movió el saldo
    assert stats["by_rule"] == {"de_libreta": 3, "a_libreta": 2, "liquidacion": 1}
    assert stats["moves"] == {"ingreso>traspaso": 3, "gasto>traspaso": 2, "gasto>gasto": 1}
    assert bank_sync.backup_path().exists() and bank_sync.last_reclass()["backup"] == bank_sync.backup_path().name
    by = by_ref()
    assert [by[r]["transfer_label"] for r in ("ret-vieja", "apo-vieja", "ret-mismo-dia", "apo-nueva", "ret-posterior")] \
        == ["LEP → Boursobank", "Boursobank → LEP", "LEP → Boursobank", "Boursobank → LEP", "LEP → Boursobank"]
    assert by["tarjeta"]["description"] == LIQUIDACION and by["tarjeta"]["kind"] == "gasto"
    # lo que tocó el dueño se respeta
    assert (by["ret-editada"]["kind"], by["ret-editada"]["description"]) == ("ingreso", "Regalo de la abuela")
    assert (by["apo-con-categoria"]["kind"], by["apo-con-categoria"]["category_key"]) == ("gasto", "hogar")
    # Saldo del LEP: solo lo POSTERIOR a ponerlo (+200,00 y −25,00); lo histórico no lo toca y
    # lo del mismo día queda por revisar. El saldo que da el banco, igual.
    assert stats["manual_adjusted"] == 2 and stats["balance_delta"] == {"lep": 20000 - 2500} and stats["review"] == 1
    assert balance("lep") == 500000 - 1000 + 20000 - 2500 and balance("boursobank") == 10000
    assert [r["delta_cents"] for r in bank_sync.pending_reviews()] == [-5000]
    assert len(txs()) == n and sum(abs(t["amount_cents"]) for t in txs()) == total
    # una sola vez: ni el segundo arranque ni otra sincronización cambian nada
    assert bank_sync.sync("boursobank")["new"] == 0 and balance("lep") == 500000 - 1000 + 20000 - 2500
    before = snapshot()
    assert bank_sync.reclassify_if_needed() is None and bank_sync.reclassify()["changed"] == 0
    assert bank_sync.sync("boursobank")["new"] == 0
    assert snapshot() == before


def test_reclasificar_no_duplica_lo_que_el_dueno_apunto_a_mano(eb, monkeypatch):
    from app import bank_sync, repo
    with monkeypatch.context() as old:
        old_version(old)
        connect(eb, [tx("apo", "800.00", days_ago(20), remit=[A_LIBRETA])])
        bank_sync.sync("boursobank", first=True)
    repo.set_setting(bank_sync.RULES_KEY, 1)
    mine = repo.add_transfer("boursobank", "lep", 80000, when=days_ago(19), description="Ahorro del mes")
    lep = balance("lep")
    stats = bank_sync.reclassify_if_needed()
    assert stats["merged"] == 1 and [t["id"] for t in txs()] == [mine] and balance("lep") == lep
    assert repo.savings_flow(days_ago(40), days_ago(0))["in_cents"] == 80000
    assert bank_sync.sync("boursobank")["new"] == 0 and len(txs()) == 1      # la del banco no vuelve


# ───────────────────────── Ahorro: aportado y retirado ─────────────────────────

def test_ahorro_cuenta_los_traspasos_del_banco_una_sola_vez(eb):
    from app import bank_sync, repo
    mine = repo.add_transfer("boursobank", "lep", 20000, when=days_ago(3), description="Ahorro del mes")
    connect(eb, rows_mixed(), lep=repo.account("lep")["balance_cents"])
    bank_sync.sync("boursobank", first=True)
    # La aportación apuntada a mano y la del banco son la misma: una fila, la del dueño.
    assert by_ref()["apo-nueva"]["id"] == mine and len(txs()) == 7
    flow = repo.savings_flow(days_ago(40), days_ago(0))
    assert flow == {"in_cents": 80000 + 20000, "out_cents": 30000 + 5000 + 1000, "net_cents": 100000 - 36000}
    plan = repo.reparto()
    # «Aportado este mes» es NETO: lo que entró al ahorro menos lo que salió, nunca menos de 0.
    period = repo.savings_flow(plan["start"], plan["end"])
    assert plan["savings"]["done_cents"] == max(0, period["in_cents"] - period["out_cents"])
    assert (plan["savings"]["in_cents"], plan["savings"]["out_cents"], plan["savings"]["net_cents"]) == \
        (period["in_cents"], period["out_cents"], period["net_cents"])
    # Una retirada que el dueño apunta DESPUÉS de que el banco trajera ese traspaso no lo cuenta
    # dos veces ni vuelve a bajar el saldo: se queda con el motivo y los reembolsos.
    lep, n = balance("lep"), len(txs())
    wd = repo.add_withdrawal("lep", 1000, "Dentista", when=days_ago(1), expects_refund=True, refund_expected_cents=700)
    assert len(txs()) == n and balance("lep") == lep and repo.savings_flow(days_ago(40), days_ago(0)) == flow
    assert repo.withdrawal(wd)["pending_cents"] == 700
    repo.delete_withdrawal(wd)
    assert len(txs()) == n and balance("lep") == lep
    # Sin traspaso del banco, la retirada sigue creando el suyo.
    wd = repo.add_withdrawal("lep", 4400, "Gafas", when=days_ago(1))
    assert len(txs()) == n + 1 and balance("lep") == lep - 4400


def test_convertir_a_mano_un_abono_en_retirada_de_la_libreta_mueve_su_saldo(eb):
    from app import bank_sync, repo
    connect(eb, [tx("nuevo", "80.00", days_ago(1), debit=False, remit=["VIR SEPA CAISSE DU NORD"]),
                 tx("viejo", "60.00", days_ago(30), debit=False, remit=["VIR SEPA CAISSE DU NORD"])])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert by["nuevo"]["kind"] == "ingreso" and balance("lep") == 500000
    repo.update_transaction(by["nuevo"]["id"], kind="traspaso", account="lep", counterpart="boursobank")
    repo.update_transaction(by["viejo"]["id"], kind="traspaso", account="lep", counterpart="boursobank")
    assert balance("lep") == 500000 - 8000 and balance("boursobank") == 10000   # el antiguo ya estaba en el saldo
    repo.update_transaction(by["nuevo"]["id"], kind="ingreso", account="boursobank")
    assert balance("lep") == 500000 and by_ref()["nuevo"]["amount_cents"] == 8000


# ───────────────────────── aprender de lo que decide el dueño ─────────────────────────

def people_rows():
    ines = ["VIR INST INES VIDAL", "Virement depuis BoursoBank"]
    return [
        tx("i1", "40.00", days_ago(30), remit=ines),
        tx("i2", "45.00", days_ago(9), remit=ines),
        tx("i3", "50.00", days_ago(2), remit=ines),
        tx("i-entra", "15.00", days_ago(3), debit=False, remit=["VIR INST INES VIDAL"]),
        tx("hugo", "20.00", days_ago(4), remit=[f"VIR INST {FAMILIAR}", "Virement depuis BoursoBank"]),
        tx("yo", "89.00", days_ago(4), remit=["VIR INST LUCAS MARTIN FERRER SO", "Virement depuis BoursoBank"]),
        tx("super", "12.00", days_ago(4), remit=["CARTE 12/03 SUPER U"]),
    ]


def rules():
    return table("bank_party_rules")


def edit(web, t, tipo, account="boursobank", destino=""):
    return web.post(f"/movimientos/{t['id']}", data={
        "tipo": tipo, "amount": f"{abs(t['amount_cents']) // 100},00", "description": t["description"],
        "account": account, "destino": destino, "date": t["date"]}, follow_redirects=False)


def test_la_otra_parte_de_una_transferencia():
    from app import bank_sync
    assert bank_sync.party_of("", "VIR INST INES VIDAL | Virement depuis BoursoBank") == ("INES VIDAL", "ines vidal")
    assert bank_sync.party_of("Inès Vidal", "To Inès Vidal", "TRANSFER") == ("Inès Vidal", "ines vidal")
    assert bank_sync.party_of("", "From Ines Vidal", "TRANSFER")[1] == "ines vidal"
    assert bank_sync.party_of("", A_LIBRETA)[1] == "virement depuis boursobank"
    assert bank_sync.party_of("", f"VIR SEPA {FAMILIAR}")[1] == "hugo martin ferrer soto"
    # no son transferencias con alguien: tarjeta, cajero, comisión, cambio, bolsillo, sin nombre
    for party, raw, code in [("Super U", "Super U", "CARD_PAYMENT"), ("", "CARTE 12/03 SUPER U", ""),
                             ("", "Cash at Banco Uno", "ATM"), ("", "Premium plan fee", "FEE"),
                             ("", "Exchanged to TRY", "EXCHANGE"), ("", "To EUR Vacaciones", "TRANSFER"),
                             ("", "PRLV SEPA OPERADOR MOVIL", ""), ("", "", "")]:
        assert bank_sync.party_of(party, raw, code) == ("", ""), raw


def test_aprender_ofrece_aplica_recuerda_y_deshace(eb, web):
    from app import bank_sync
    set_by_hand("revolut", 30000, 5)
    connect(eb, people_rows())
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert [by[r]["kind"] for r in ("i1", "i2", "i3", "i-entra", "hugo", "yo")] \
        == ["gasto", "gasto", "gasto", "ingreso", "gasto", "traspaso"]
    start = snapshot()

    # Cambiar solo la descripción no ofrece nada.
    r = web.post(f"/movimientos/{by['i1']['id']}", data={
        "tipo": "gasto", "amount": "40,00", "description": "Alquiler", "account": "boursobank", "date": by["i1"]["date"]},
        follow_redirects=False)
    assert r.status_code == 303
    by = by_ref()
    # Cambiar el TIPO: guarda y ofrece, en la misma hoja, hacer lo mismo con los otros de esa persona
    # (el que el dueño ya había retocado a mano, i1, no cuenta: es suyo).
    r = edit(web, by["i3"], "traspaso", destino="revolut")
    assert r.status_code == 200 and "data-aprender" in r.text
    assert "¿Hacer lo mismo con el otro movimiento de «INES VIDAL»?" in r.text and "traspaso a Revolut" in r.text
    assert by_ref()["i3"]["transfer_label"] == "Boursobank → Revolut" and rules() == []
    assert balance("revolut") == 30000 + 5000                              # posterior a poner ese saldo

    # «No, solo este»: no se recuerda nada ni se toca ningún otro.
    r = web.post(f"/movimientos/{by['i3']['id']}/aprender", data={"otros": "0"}, follow_redirects=False)
    assert r.status_code == 303 and rules() == [] and by_ref()["i2"]["kind"] == "gasto"

    # «Sí»: cambia los demás y lo recuerda. El nombre no viaja en la URL.
    before_yes = snapshot()
    r = web.post(f"/movimientos/{by['i3']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "INES" not in r.headers["location"].upper()
    by = by_ref()
    assert (by["i2"]["kind"], by["i2"]["transfer_label"], by["i2"]["balance_applied"]) == \
        ("traspaso", "Boursobank → Revolut", 0)                            # anterior al saldo: no lo mueve
    assert (by["i1"]["kind"], by["i1"]["description"]) == ("gasto", "Alquiler")           # lo tocó el dueño
    assert [by[r]["kind"] for r in ("i-entra", "hugo", "yo", "super")] == ["ingreso", "gasto", "traspaso", "gasto"]
    assert balance("revolut") == 35000
    (rule,) = rules()
    assert (rule["party"], rule["debit"], rule["kind"], rule["other_account"]) == ("ines vidal", 1, "traspaso", "revolut")
    page = web.get(f"/movimientos/{by['i2']['id']}").text
    assert "data-aprendido" in page and "son <strong class=\"font-semibold\">traspasos a Revolut</strong>" in page
    assert "data-aprendido" not in web.get(f"/movimientos/{by['hugo']['id']}").text

    # Lo que llegue después de esa persona entra ya así (y mueve el saldo llevado a mano una vez);
    # repasar las reglas no lo deshace.
    eb.transactions[B] = eb.transactions[B] + [
        tx("i4", "55.00", days_ago(0), remit=["VIR INST INES VIDAL", "Virement depuis BoursoBank"]),
        tx("hugo2", "21.00", days_ago(0), remit=[f"VIR INST {FAMILIAR}", "Virement depuis BoursoBank"])]
    assert bank_sync.sync("boursobank")["new"] == 2
    by = by_ref()
    assert (by["i4"]["transfer_label"], by["hugo2"]["kind"]) == ("Boursobank → Revolut", "gasto")
    assert balance("revolut") == 35000 + 5500
    learned = snapshot()
    assert bank_sync.reclassify()["changed"] == 0 and snapshot() == learned

    # Deshacer: lo que cambió el «sí» vuelve exactamente a como estaba; la regla se quita.
    # (i4 llegó después: lo importó la regla, no lo cambió el «sí»; se queda.)
    r = web.post(f"/movimientos/{by['i2']['id']}/aprender/deshacer", follow_redirects=False)
    assert r.status_code == 303 and rules() == []
    after = {t["id"]: t for t in snapshot()[0]}
    cols = ("account_id", "counterpart_account_id", "amount_cents", "kind", "description", "balance_applied",
            "bank_auto", "date", "external_id")
    for old in before_yes[0]:
        assert {c: after[old["id"]][c] for c in cols} == {c: old[c] for c in cols}
    old_i2 = next(t for t in before_yes[0] if t["id"] == by["i2"]["id"])
    same = lambda row: {k: v for k, v in row.items() if k != "day_order"}     # el orden del día lo pone cada sincronización
    assert same(after[by["i2"]["id"]]) == same(old_i2) and balance("revolut") == 35000 + 5500
    assert start[2] == snapshot()[2]                                       # bank_ignored, intacto
    eb.transactions[B] = eb.transactions[B] + [
        tx("i5", "9.00", days_ago(0), remit=["VIR INST INES VIDAL", "Virement depuis BoursoBank"])]
    bank_sync.sync("boursobank")
    assert by_ref()["i5"]["kind"] == "gasto"                               # ya no se aplica


def test_una_decision_posterior_sustituye_y_lo_tocado_a_mano_gana(eb, web):
    from app import bank_sync, repo
    connect(eb, [tx(f"a{n}", f"{100 + n}.00", days_ago(40 - n), remit=[A_LIBRETA]) for n in range(5)])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert all(t["transfer_label"] == "Boursobank → LEP" for t in by.values())
    # El dueño dice que uno de esos NO era ahorro, y que los demás tampoco.
    r = edit(web, by["a0"], "gasto")
    assert r.status_code == 200 and "los otros 4 movimientos de «Virement depuis BoursoBank»" in r.text
    web.post(f"/movimientos/{by['a0']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    by = by_ref()
    assert all(t["kind"] == "gasto" and t["counterpart_key"] is None for t in by.values())
    assert by["a1"]["description"] == "Virement depuis BoursoBank"         # ya no dice «Guardado en el LEP»
    assert [(r["kind"], r["other_account"]) for r in rules()] == [("gasto", None)]
    assert repo.savings_flow(days_ago(60), days_ago(0))["in_cents"] == 0
    # Uno lo cambia a mano después (otra descripción): ya es suyo.
    repo.update_transaction(by["a1"]["id"], description="Reforma de la cocina")
    # Se lo piensa mejor: sí era ahorro. La decisión nueva sustituye a la anterior.
    r = edit(web, by["a2"], "traspaso", destino="lep")
    assert r.status_code == 200 and "los otros 2 movimientos" in r.text    # a3 y a4; ni a0 ni a1
    web.post(f"/movimientos/{by['a2']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    by = by_ref()
    assert [by[r]["kind"] for r in ("a0", "a1", "a2", "a3", "a4")] == ["gasto", "gasto", "traspaso", "traspaso", "traspaso"]
    assert by["a1"]["description"] == "Reforma de la cocina" and by["a3"]["description"] == "Guardado en el LEP"
    assert [(r["kind"], r["other_account"]) for r in rules()] == [("traspaso", "lep")]
    # Deshacer la segunda devuelve la primera (y sus filas a gasto), no lo anterior a todo.
    web.post(f"/movimientos/{by['a3']['id']}/aprender/deshacer", follow_redirects=False)
    by = by_ref()
    assert [by[r]["kind"] for r in ("a3", "a4")] == ["gasto", "gasto"] and by["a2"]["kind"] == "traspaso"
    assert [(r["kind"], r["other_account"]) for r in rules()] == [("gasto", None)]


def test_deshacer_respeta_lo_que_el_dueno_cambio_despues(eb, web):
    from app import bank_sync, repo
    connect(eb, people_rows())
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    assert edit(web, by["i3"], "traspaso", destino="revolut").status_code == 200
    web.post(f"/movimientos/{by['i3']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    repo.update_transaction(by["i1"]["id"], description="Fianza del piso")  # cambiado después, uno a uno
    done = bank_sync.learn_undo(rules()[0]["id"])
    assert done == {"restored": 1, "skipped": 1}
    by = by_ref()
    assert (by["i1"]["kind"], by["i1"]["description"]) == ("traspaso", "Fianza del piso")
    assert by["i2"]["kind"] == "gasto" and by["i3"]["kind"] == "traspaso"   # i3 lo cambió el dueño: se queda


def test_decidir_sobre_mi_propio_nombre_no_alcanza_a_un_familiar(eb, web):
    from app import bank_sync
    connect(eb, people_rows() + [
        tx("yo2", "30.00", days_ago(6), remit=["VIR INST LUCAS MARTIN FERRER SO", "Virement depuis BoursoBank"]),
        tx("apellidos", "33.00", days_ago(6), remit=["VIR INST MARTIN FERRER SOTO", "Virement depuis BoursoBank"])])
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    # Solo el nombre completo del titular es «de mí para mí»; los apellidos solos, o con otro nombre, no.
    assert [by[r]["kind"] for r in ("yo", "yo2", "hugo", "apellidos")] == ["traspaso", "traspaso", "gasto", "gasto"]
    # El dueño decide que lo que va a su nombre NO es un traspaso: alcanza a su otra fila, y a nadie más.
    r = edit(web, by["yo"], "gasto")
    assert r.status_code == 200 and "el otro movimiento de" in r.text
    web.post(f"/movimientos/{by['yo']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    after = by_ref()
    assert after["yo2"]["kind"] == "gasto" and [r["party"] for r in rules()] == ["lucas martin ferrer so"]
    assert (after["hugo"], after["apellidos"]) == (by["hugo"], by["apellidos"])
    # Y lo que decide para el familiar (traspaso a otra cuenta) no alcanza a las filas del dueño.
    r = edit(web, after["hugo"], "traspaso", destino="revolut")
    assert r.status_code == 200 and "los próximos movimientos de" in r.text
    web.post(f"/movimientos/{by['hugo']['id']}/aprender", data={"otros": "1"}, follow_redirects=False)
    last = by_ref()
    assert last["hugo"]["transfer_label"] == "Boursobank → Revolut"
    assert (last["yo"], last["yo2"], last["apellidos"]) == (after["yo"], after["yo2"], after["apellidos"])
    assert sorted(r["party"] for r in rules()) == ["hugo martin ferrer soto", "lucas martin ferrer so"]


def test_sin_nada_que_aprender_la_hoja_guarda_como_siempre(eb, web):
    from app import bank_sync
    connect(eb, people_rows())
    bank_sync.sync("boursobank", first=True)
    by = by_ref()
    # Un pago con tarjeta no es una transferencia: cambiarle el tipo no ofrece nada.
    assert edit(web, by["super"], "reembolso").status_code == 303
    # Un movimiento apuntado a mano, tampoco.
    from app import repo
    mine = repo.add_transaction("boursobank", 1200, "Cena", kind="gasto")
    assert edit(web, repo.transaction(mine), "ingreso").status_code == 303
    # Responder a una oferta de un movimiento que ya no existe no rompe nada.
    assert web.post("/movimientos/999999/aprender", data={"otros": "1"}, follow_redirects=False).status_code == 303
    assert web.post(f"/movimientos/{by['super']['id']}/aprender/deshacer", follow_redirects=False).status_code == 303
    assert rules() == []
