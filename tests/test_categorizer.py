"""Categorización: limpieza del comercio, minimización de datos, reglas, aprendizaje y Claude (simulado)."""
import json
import re

import pytest

from app import categorizer, db, repo
from tests.claude_fake import (KEY, categorize_reply, connection_error, fake_claude, set_key,  # noqa: F401
                               status_error, timeout_error)


def _gasto(desc, cents=1250, account="revolut", raw=None, when="2026-12-10", category=None):
    tx = repo.add_transaction(account, cents, desc, when=when, kind="gasto", category=category)
    if raw is not None:
        with db.connect() as con:
            con.execute("UPDATE transactions SET raw_description = ? WHERE id = ?", (raw, tx))
    return tx


def _row(tx_id):
    with db.connect() as con:
        r = con.execute("SELECT t.category_source, c.key FROM transactions t LEFT JOIN categories c"
                        " ON c.id = t.category_id WHERE t.id = ?", (tx_id,)).fetchone()
    return r["key"], r["category_source"]


# ───────────────────────── merchant_key ─────────────────────────

@pytest.mark.parametrize("raw,key", [
    ("PAIEMENT PAR CARTE 12/11 CARREFOUR CITY PARIS 15 CB*1234", "carrefour city"),
    ("CARTE 03/12 FNAC PARIS", "fnac"),
    ("PRLV SEPA FREE MOBILE FR76 3000 4000 0312 3456 7890 189", "free mobile"),
    ("ACHAT CB UBER EATS 12,50 EUR", "uber eats"),
    ("XXXX XXXX 1234 LIDL", "lidl"),
    ("Cinéma UGC", "cinema ugc"),
    ("Monop'", "monop"),
    ("H&M PARIS", "h&m"),
    ("AMZN Mktp FR*AB12CD", "amzn mktp"),
    ("12345678901", ""),
    ("   ", ""),
    ("", ""),
    ("CB 1234 09/12 14:32", ""),
])
def test_merchant_key(raw, key):
    assert categorizer.merchant_key(raw) == key


def test_merchant_key_nunca_falla():
    for weird in [None, 123, "\x00\x01", "é" * 5000, "%%%%", "a" * 10000]:
        out = categorizer.merchant_key(weird)  # type: ignore[arg-type]
        assert isinstance(out, str) and len(out) <= categorizer.MAX_KEY_LEN


# ───────────────────────── lo que se envía (minimización) ─────────────────────────

NASTY = [
    "PAIEMENT CB 4970 1012 3456 7890 MONOPRIX 12/12 PARIS",
    "CARTE X1234 18/11 DECATHLON 45,90EUR FR",
    "PRLV SEPA ORANGE FR7630004000031234567890143 RUM ABC123456",
    "Restaurant Le Sud tel 06 12 34 56 78 contact@lesud.fr",
    "Achat https://shop.example.com/pedido/998877 Zalando",
    "Uber *trip 2026-12-01 ref 88123412",
    "DR MARTIN DENTISTE +33 1 23 45 67 89",
    "Pago en MERCADONA 28/11/2026 importe 23.45",
]
TRANSFERS = ["VIR SEPA MARIE DUPONT", "VIREMENT A JEAN MARTIN loyer", "Transferencia a Mamá",
             "SEPA Pierre Durand", "Bizum a Lucía", "LYDIA Paul", "Virement instantané M. X"]


@pytest.mark.parametrize("raw", NASTY)
def test_scrubber_quita_datos(raw):
    sent = categorizer.claude_text(raw)
    assert sent, raw
    assert not re.search(r"\d{2,}", sent), sent            # ni importes, ni fechas, ni tarjetas, ni teléfonos
    assert "@" not in sent and "http" not in sent and "fr76" not in sent
    assert "eur" not in sent.split()


@pytest.mark.parametrize("raw", TRANSFERS)
def test_scrubber_no_envia_transferencias(raw):
    assert categorizer.claude_text(raw) == ""


def test_scrubber_prelevement_si():
    assert categorizer.claude_text("PRLV SEPA FREE MOBILE") == "free mobile"


# ───────────────────────── reglas ─────────────────────────

def test_reglas_incluidas(empty_db):
    lidl = _gasto("CARTE 12/11 LIDL PARIS")
    navigo = _gasto("PRLV SEPA NAVIGO ANNUEL")
    raro = _gasto("Tienda Rarísima")
    ingreso = repo.add_transaction("boursobank", 5000, "Carrefour reembolso", kind="ingreso")
    traspaso = repo.add_transfer("boursobank", "revolut", 1000, description="Carrefour")
    r = categorizer.categorize_pending(use_claude=False)
    assert r == {"reglas": 2, "mcc": 0, "claude": 0, "sin_categoria": 1, "no_enviados": 0, "en_espera": 0, "a_mano": 0,
                 "buscando": 0, "error": None, "claude_estado": "no_pedido"}
    assert _row(lidl) == ("comida", "regla")
    assert _row(navigo) == ("transporte", "regla")
    assert _row(raro) == (None, None)
    assert repo.transaction(ingreso)["category_key"] is None
    assert repo.transaction(traspaso)["category_key"] is None


def test_no_toca_lo_manual(empty_db):
    tx = _gasto("Lidl")
    categorizer.mark_manual(tx)                    # el dueño lo dejó «Sin categoría» a propósito
    r = categorizer.categorize_pending(use_claude=False)
    assert r["reglas"] == 0 and _row(tx) == (None, "manual")
    assert categorizer.count_pending() == 0


def test_texto_del_banco_si_no_hay_descripcion(empty_db):
    tx = _gasto("", raw="CARTE 01/12 SNCF CONNECT")
    categorizer.categorize_pending(use_claude=False)
    assert _row(tx) == ("transporte", "regla")


def test_limite(empty_db):
    for i in range(5):
        _gasto("Lidl", when=f"2026-12-0{i + 1}")
    assert categorizer.categorize_pending(use_claude=False, limit=2)["reglas"] == 2
    assert categorizer.count_pending() == 3


def test_aprender_y_precedencia(empty_db):
    a = _gasto("CARTE 01/12 TIENDA PEPE")
    b = _gasto("CARTE 05/12 TIENDA PEPE PARIS")
    c = _gasto("CARTE 06/12 TIENDA PEPE")
    manual_ya = _gasto("TIENDA PEPE", category="ocio")
    categorizer.mark_manual(manual_ya)
    with db.connect() as con:              # c lo había categorizado Claude
        con.execute("UPDATE transactions SET category_id = (SELECT id FROM categories WHERE key='ropa'),"
                    " category_source = 'claude' WHERE id = ?", (c,))
        con.execute("INSERT INTO category_rules (pattern, category_id, source) VALUES"
                    " ('tienda pepe', (SELECT id FROM categories WHERE key='ropa'), 'claude')")
    repo.update_transaction(a, category="hogar")
    more = categorizer.learn(a, "hogar")
    assert more == 2
    assert _row(a) == ("hogar", "manual")
    assert _row(b) == ("hogar", "regla") and _row(c) == ("hogar", "regla")
    assert _row(manual_ya) == ("ocio", "manual")             # lo manual nunca se toca
    rules = categorizer.rules()
    assert [(r["pattern"], r["source"], r["category_key"]) for r in rules] == [("tienda pepe", "manual", "hogar")]
    # Un gasto nuevo del mismo comercio sigue la regla manual
    d = _gasto("CARTE 09/12 TIENDA PEPE")
    categorizer.categorize_pending(use_claude=False)
    assert _row(d) == ("hogar", "regla")


def test_manual_gana_a_claude_y_base(empty_db):
    def rule(pattern, cat, source):
        with db.connect() as con:
            con.execute("INSERT INTO category_rules (pattern, category_id, source) VALUES"
                        " (?, (SELECT id FROM categories WHERE key = ?), ?)", (pattern, cat, source))
    rule("lidl express", "salud", "claude")
    rule("lidl", "ropa", "manual")
    tx = _gasto("Lidl express")
    categorizer.categorize_pending(use_claude=False)
    assert _row(tx)[0] == "ropa"                 # la manual gana aunque la de Claude sea más larga
    with db.connect() as con:
        con.execute("DELETE FROM category_rules WHERE source = 'manual'")
    tx2 = _gasto("Lidl express")
    categorizer.categorize_pending(use_claude=False)
    assert _row(tx2)[0] == "salud"               # Claude gana a la suposición incluida (comida)
    # Aprender de un gasto que había puesto Claude lo cambia en los demás de Claude/regla
    repo.update_transaction(tx2, category="hogar")
    assert categorizer.learn(tx2, "hogar") == 1
    assert _row(tx2) == ("hogar", "manual")
    assert _row(tx) == ("hogar", "regla")        # «tx» lo había puesto una regla y es el mismo comercio
    assert [(r["pattern"], r["source"]) for r in categorizer.rules()][0] == ("lidl express", "manual")


def test_borrar_regla(empty_db):
    tx = _gasto("Tienda Pepe")
    categorizer.learn(tx, "hogar")
    rid = categorizer.rules()[0]["id"]
    assert categorizer.delete_rule(rid) and not categorizer.delete_rule(rid)
    assert categorizer.rules() == []


# ───────────────────────── Claude ─────────────────────────

def test_claude_categoriza_y_guarda_regla(empty_db, fake_claude):
    set_key()
    a = _gasto("CARTE 01/12 TIENDA PEPE PARIS 45,10", cents=4510)
    b = _gasto("CARTE 03/12 TIENDA PEPE", cents=990)
    c = _gasto("ZAPATERIA LOLA")
    t = _gasto("VIR SEPA MARIE DUPONT", cents=5000)
    lidl = _gasto("Lidl")
    fake_claude.replies = [categorize_reply({"tienda pepe": "hogar", "zapateria lola": "ropa"})]
    r = categorizer.categorize_pending()
    assert r["reglas"] == 1 and r["claude"] == 3 and r["sin_categoria"] == 1 and r["error"] is None
    assert _row(a) == ("hogar", "claude") and _row(b) == ("hogar", "claude") and _row(c) == ("ropa", "claude")
    assert _row(t) == (None, None) and _row(lidl) == ("comida", "regla")
    reqs = fake_claude.requests()
    assert len(reqs) == 1
    p = reqs[0]
    assert p["model"] == "claude-haiku-5-5"
    assert p["output_config"]["format"]["type"] == "json_schema"
    sent = json.dumps(p, ensure_ascii=False)
    # Solo los comercios limpios: ni importes, ni fechas, ni la transferencia, ni la clave
    assert "tienda pepe" in sent and "zapateria lola" in sent
    assert "45,10" not in sent and "4510" not in sent and "01/12" not in sent and "2026" not in sent
    assert "marie" not in sent.lower() and "dupont" not in sent.lower() and "lidl" not in sent.lower()
    assert KEY not in sent
    init = [k for n, k in fake_claude.calls if n == "init"][0]
    assert init["api_key"] == KEY and init["timeout"] <= 25
    assert {(r["pattern"], r["source"]) for r in categorizer.rules()} == {("tienda pepe", "claude"),
                                                                          ("zapateria lola", "claude")}
    # Un gasto nuevo del mismo comercio ya no pregunta a Claude
    d = _gasto("TIENDA PEPE")
    fake_claude.calls.clear()
    categorizer.categorize_pending()
    assert _row(d) == ("hogar", "regla") and fake_claude.requests() == []


def test_claude_respuestas_raras(empty_db, fake_claude):
    set_key()
    a = _gasto("TIENDA PEPE")
    b = _gasto("COSA RARA")
    c = _gasto("OTRA COSA")
    fake_claude.replies = [categorize_reply({"tienda pepe": "inventada", "cosa rara": "desconocida",
                                             "no preguntado": "comida", "otra cosa": "otros"})]
    r = categorizer.categorize_pending()
    assert r["claude"] == 1 and r["error"] is None
    assert _row(a) == (None, None) and _row(b) == (None, None) and _row(c) == ("otros", "claude")
    assert [x["pattern"] for x in categorizer.rules()] == ["otra cosa"]
    # «cosa rara» no se vuelve a preguntar; «tienda pepe» (respuesta descartada) sí
    fake_claude.replies = [categorize_reply({})]
    categorizer.categorize_pending()
    last = json.dumps(fake_claude.requests()[-1], ensure_ascii=False)
    assert "tienda pepe" in last and "cosa rara" not in last


@pytest.mark.parametrize("reply", [
    "esto no es json", "{\"resultados\": 3}", "{}", "",
    status_error("AuthenticationError", 401), status_error("NotFoundError", 404),
    status_error("InternalServerError", 500), timeout_error(), connection_error(),
    ValueError("cualquier cosa"),
])
def test_claude_falla_nunca_lanza(empty_db, fake_claude, reply, caplog):
    set_key()
    a = _gasto("TIENDA PEPE")
    lidl = _gasto("Lidl")
    fake_claude.replies = [reply]
    r = categorizer.categorize_pending()
    assert r["reglas"] == 1 and r["claude"] == 0 and r["sin_categoria"] == 1
    assert r["error"] and r["claude_estado"] == "fallo"
    assert "sk-ant" not in r["error"] and "secreto" not in r["error"] and "detalle interno" not in r["error"]
    assert _row(a) == (None, None) and _row(lidl) == ("comida", "regla")
    assert KEY not in caplog.text and "detalle interno" not in caplog.text


def test_claude_respuesta_cortada(empty_db, fake_claude):
    from tests.claude_fake import message
    set_key()
    _gasto("TIENDA PEPE")
    fake_claude.replies = [message(categorize_reply({"tienda pepe": "hogar"}), stop_reason="max_tokens")]
    r = categorizer.categorize_pending()
    assert r["claude"] == 0 and r["error"]


@pytest.mark.parametrize("setup,estado", [
    ("offline", "sin_red"), ("sin_clave", "sin_clave"), ("desactivado", "desactivado"),
])
def test_sin_red_cuando_no_toca(empty_db, fake_claude, monkeypatch, setup, estado):
    set_key()
    if setup == "offline":
        monkeypatch.setenv("HUCHA_OFFLINE", "1")
    elif setup == "sin_clave":
        set_key("")
    else:
        repo.set_setting("ai_auto_categorize", "0")
    _gasto("TIENDA PEPE")
    r = categorizer.categorize_pending()
    assert r["claude_estado"] == estado and r["error"] is None and r["sin_categoria"] == 1
    assert fake_claude.calls == []


def test_lotes(empty_db, fake_claude, monkeypatch):
    set_key()
    monkeypatch.setattr(categorizer, "BATCH", 2)
    for name in ["alfa tienda", "beta tienda", "gamma tienda", "delta tienda", "epsilon tienda"]:
        _gasto(name)
    fake_claude.default = categorize_reply({})
    categorizer.categorize_pending()
    reqs = fake_claude.requests()
    assert len(reqs) == 3
    assert all(len(re.findall(r"tienda", r["messages"][0]["content"])) <= 2 for r in reqs)


def test_toast():
    t, k = categorizer.summary_toast({"reglas": 9, "claude": 2, "sin_categoria": 1, "error": None,
                                      "claude_estado": "usado"})
    assert t == "9 por reglas, 2 con Claude, 1 sin categoría." and k == "ok"
    t, k = categorizer.summary_toast({"reglas": 3, "claude": 0, "sin_categoria": 2, "error": None,
                                      "claude_estado": "sin_clave"})
    assert "Claude no se ha usado" in t and k == "aviso"
    t, k = categorizer.summary_toast({"reglas": 0, "claude": 0, "sin_categoria": 2, "error": "La clave no es válida o se ha revocado.",
                                      "claude_estado": "fallo"})
    assert "Claude no ha funcionado" in t and "clave" in t and k == "aviso"
