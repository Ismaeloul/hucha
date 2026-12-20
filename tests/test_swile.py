"""Swile: cliente HTTP (app/swile.py), importación (app/swile_sync.py) y pantallas (/swile).

Todo contra el Swile falso de tests/test_swile_fake.py. Nada sale a la red.
"""
from __future__ import annotations

import inspect
import json
import logging
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest

from tests.test_swile_fake import (CODE, EMAIL, GIFT_ID, PASSWORD, PASTED, balance, day, emission, html_response,
                                   link, op, part, sw, txs, wallet, web)  # noqa: F401  (fixtures)


def _state():
    from app import swile_sync
    return swile_sync.state()


def _file():
    from app import swile_sync
    path = swile_sync.token_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


# ───────────────────────── lectura de importes ─────────────────────────

def test_saldo_solo_si_las_unidades_son_inequivocas():
    from app import swile
    eur = {"iso3": "EUR", "decimalPosition": 2}
    assert swile.wallet_cents({"value": 9413, "currency": eur}) == (9413, "")             # céntimos (observado)
    assert swile.wallet_cents({"value": 94.13, "currency": {"iso3": "EUR"}}) == (9413, "")  # euros (informe)
    assert swile.wallet_cents({"value": 0, "currency": eur}) == (0, "")
    assert swile.wallet_cents({"value": 94, "currency": {"iso3": "EUR"}}) == (None, "unidades")   # ¿94 € o 94 cts?
    assert swile.wallet_cents({"value": 94.13, "currency": eur}) == (None, "unidades")
    assert swile.wallet_cents({"value": "94.13", "currency": eur}) == (None, "unidades")
    assert swile.wallet_cents({"value": True, "currency": eur}) == (None, "unidades")
    assert swile.wallet_cents({"value": -5, "currency": eur}) == (None, "unidades")
    assert swile.wallet_cents({"value": 99_999_999, "currency": eur}) == (None, "unidades")
    assert swile.wallet_cents({"value": 1000, "currency": {"iso3": "USD", "decimalPosition": 2}}) == (None, "moneda")
    assert swile.wallet_cents(None) == (None, "unidades")


def test_importe_de_una_operacion_tiene_que_ser_un_entero_de_centimos():
    from app import swile
    assert swile.part_cents({"value": -2150, "currency": {"iso3": "EUR", "decimalPosition": 2}}) == (-2150, "")
    assert swile.part_cents({"value": -2150, "currency": {"iso_3": "EUR"}}) == (-2150, "")
    assert swile.part_cents({"value": -2150.0}) == (None, "unidades")       # ¿2150 céntimos o 2150 euros?: no se adivina
    assert swile.part_cents({"value": -13.0}) == (None, "unidades")
    assert swile.part_cents({"value": -21.5}) == (None, "unidades")
    assert swile.part_cents({"value": "-2150"}) == (None, "unidades")
    assert swile.part_cents({"value": -2150, "currency": {"iso3": "EUR", "decimalPosition": 0}}) == (None, "unidades")
    assert swile.part_cents({"value": -99_999_999}) == (None, "unidades")
    assert swile.part_cents({"value": -2150, "currency": {"iso3": "CHF"}}) == (None, "moneda")


def test_una_operacion_en_snake_case_tambien_se_lee():
    """La forma del informe (neobank-api): mismos campos con otro estilo de nombre."""
    from app import swile
    row, why = swile.parse_operation({
        "id": "abcdef12-0000-4000-8000-000000000001", "date": "2026-11-03T12:30:00+01:00", "name": "Sushi Inventado",
        "type": "Operations::Merchant", "display_type": "Payment", "small_icon": {"category": "sushi"},
        "amount": {"value": -1890, "currency": {"iso_3": "EUR"}},
        "transactions": [{"status": "CAPTURED", "payment_method": "Wallets::MealVoucherWallet",
                          "amount": {"value": -1890}, "wallet": {"uuid": "x", "type": "meal_voucher"}}]})
    assert why == "" and row["cents"] == 1890 and row["debit"] and row["kind"] == "gasto" and row["food"]
    assert row["date"] == "2026-11-03" and not row["pending"]


def test_operaciones_ilegibles_no_rompen():
    from app import swile
    for bad in (None, 7, "x", {}, {"id": "abcdef12"}, {"id": "abcdef12", "date": "ayer", "transactions": []},
                {"id": "abcdef12", "date": "2026-01-01T00:00:00Z", "transactions": ["x"]},
                {"id": "abcdef12", "date": "2026-01-01T00:00:00Z", "transactions": [{"status": "CAPTURED"}]}):
        assert swile.parse_operation(bad) == (None, "invalido")


# ───────────────────────── red: solo Swile, sin redirecciones, con topes ─────────────────────────

def test_solo_habla_con_los_servidores_de_swile(sw):
    from app import swile
    for url in ("https://example.com/api", "http://directory.swile.co/oauth/token",
                "https://directory.swile.co.example.com/oauth/token"):
        with pytest.raises(swile.SwileError):
            swile._request("GET", url, headers={})
    assert sw.calls == []


def test_sin_red_no_se_sale(empty_db):
    from app import swile
    swile.set_transport(None)
    with pytest.raises(swile.SwileError) as err:
        swile.refresh_grant(PASTED)
    assert err.value.code == "OFFLINE" and err.value.transient


def test_no_sigue_redirecciones_ni_lee_respuestas_enormes(sw):
    from app import swile
    sw.raw["token"] = httpx.Response(302, headers={"location": "https://otro.example/roba"})
    with pytest.raises(swile.SwileError) as err:
        swile.refresh_grant(PASTED)
    assert err.value.code == "REDIRECT" and len(sw.calls) == 1
    sw.raw["token"] = httpx.Response(200, content=b"x" * (swile.MAX_BODY + 10))
    with pytest.raises(swile.SwileError) as err:
        swile.refresh_grant(PASTED)
    assert err.value.code == "TOO_BIG"
    sw.raw["token"] = None
    sw.raise_timeout = True
    with pytest.raises(swile.SwileError) as err:
        swile.refresh_grant(PASTED)
    assert err.value.code == "TIMEOUT"


def test_el_error_no_lleva_lo_que_dijo_swile(sw):
    from app import swile
    sw.raw["token"] = httpx.Response(400, json={"error": "invalid_grant", "error_description": "TEXTO-DEL-SERVIDOR"})
    with pytest.raises(swile.SwileError) as err:
        swile.refresh_grant(PASTED)
    assert err.value.session_gone and "TEXTO" not in err.value.message and "TEXTO" not in err.value.ref
    assert err.value.ref == "SW-INVALID_GRANT-400-invalid_grant" and PASTED not in str(err.value)


# ───────────────────────── conectar pegando el token ─────────────────────────

def test_pegar_el_token_conecta_importa_y_guarda_solo_los_tokens(web, sw):
    from app import repo, swile_sync
    sw.operations = [op("1", 2, -950), op("2", 5, -1210, "Marche Inventado", icon="market"), emission("3", 20)]
    r = web.post("/swile/token", data={"token": f'  "lunchr:rt={PASTED}"  '}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/swile/informe")
    assert PASTED not in r.headers["location"]
    saved = _file()
    assert set(saved) == {"access_token", "refresh_token", "expires_at", "saved_at"}
    assert saved["refresh_token"] != PASTED and saved["refresh_token"] in sw.refresh_valid   # el NUEVO, no el pegado
    acc = repo.account("swile")
    assert (acc["connection"], acc["connection_status"]) == ("swile", "conectada") and acc["last_sync"]
    assert balance() == 9413 and swile_sync.balance_keys() == {"swile"}
    rows = txs()
    assert [(t["external_id"][:3], t["kind"], t["amount_cents"]) for t in rows] == [
        ("sw:", "ingreso", 21000), ("sw:", "gasto", -1210), ("sw:", "gasto", -950)]
    gastos = [t for t in rows if t["kind"] == "gasto"]
    assert all(t["category"] == "comida" and t["category_source"] == "regla" and t["balance_applied"] == 0
               and t["pending"] == 0 and t["raw_description"] and t["bank_code"].startswith("SWILE") for t in gastos)
    assert rows[0]["category"] is None and rows[0]["description"] == "Titres-resto du mois"
    assert rows[1]["description"] == "Marche Inventado" and rows[1]["date"] == day(5)
    page = web.get("/swile/informe").text
    assert "Movimientos nuevos" in page and "94,13" in page
    assert sw.of("wallets")[0]["headers"]["x-api-version"] == "0"
    assert sw.of("operations")[0]["params"]["per"] == "100"
    main = web.get("/swile").text
    assert "Conectada" in main and "Sincronizar ahora" in main and 'name="password"' not in main


def test_token_rechazado_no_guarda_nada_ni_lo_devuelve(web, sw):
    from app import repo
    bad = "rtmalo000000000000000000000000000000000000Z"
    r = web.post("/swile/token", data={"token": bad})
    assert r.status_code == 422 and "SW-INVALID_GRANT-400" in r.text and bad not in r.text
    assert "ha caducado o ese token ya no vale" in r.text
    assert _file() is None and _state() == {} and repo.account("swile")["connection_status"] == "sin_conectar"


@pytest.mark.parametrize("value, text", [
    ("", "Pega el valor"),
    ("a" * 30 + "." + "b" * 400 + "." + "c" * 40, "lunchr:jwt"),
    ("con espacios en medio y cosas raras <b>", "no parece el valor"),
    ("x" * 5000, "no parece el valor"),
])
def test_token_pegado_que_no_lo_es(web, sw, value, text):
    r = web.post("/swile/token", data={"token": value})
    assert r.status_code == 422 and text in r.text and sw.calls == []
    if len(value) > 20:
        assert value not in r.text


# ───────────────────────── conectar con correo y contraseña ─────────────────────────

def _ticket(html: str) -> str:
    return html.split('name="ticket" value="', 1)[1].split('"', 1)[0]


def test_contrasena_y_codigo(web, sw):
    sw.operations = [op("1", 1, -800)]
    r = web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200 and "Código de un solo uso" in r.text and PASSWORD not in r.text
    first = sw.of("token")[0]
    assert first["body"]["grant_type"] == "password" and "authentication_code" not in first["body"]
    assert first["headers"]["x-swile-platform"] == "web" and len(first["headers"]["x-swile-signin-attempt-id"]) == 36
    assert _file() is None
    ticket = _ticket(r.text)
    # pedirlo por SMS
    r = web.post("/swile/codigo", data={"ticket": ticket, "channel": "sms"})
    assert r.status_code == 200 and "Código pedido por SMS" in r.text and sw.requested_channels == ["sms"]
    # código mal escrito: no se pregunta a Swile
    calls = len(sw.calls)
    r = web.post("/swile/codigo", data={"ticket": ticket, "code": "abc"})
    assert r.status_code == 422 and len(sw.calls) == calls
    # código equivocado: se puede volver a probar
    r = web.post("/swile/codigo", data={"ticket": ticket, "code": "000000"})
    assert r.status_code == 422 and "no ha aceptado ese código" in r.text and "SW-BAD_CODE-400" in r.text
    assert "000000" not in r.text and PASSWORD not in r.text
    r = web.post("/swile/codigo", data={"ticket": ticket, "code": " 424 242 "}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/swile/informe")
    last = sw.of("token")[-1]["body"]
    assert last["authentication_code"] == CODE and last["secondary_factor"] == "sms"
    assert {c["headers"]["x-swile-signin-attempt-id"] for c in sw.of("token")} == \
        {first["headers"]["x-swile-signin-attempt-id"]}                  # el mismo intento en los tres pasos
    assert _file()["refresh_token"] in sw.refresh_valid and _state()["via"] == "clave"
    assert len(txs()) == 1
    # el ticket ya no vale: la contraseña se ha olvidado
    r = web.post("/swile/codigo", data={"ticket": ticket, "code": CODE})
    assert r.status_code == 422 and "Empieza otra vez" in r.text


def test_sin_segundo_paso_si_swile_no_lo_pide(web, sw):
    sw.need_code = False
    r = web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and _file() is not None


def test_contrasena_equivocada(web, sw):
    r = web.post("/swile/entrar", data={"email": EMAIL, "password": "otra-cosa-distinta"})
    assert r.status_code == 422 and "no ha aceptado ese correo y esa contraseña" in r.text
    assert "SW-BAD_CREDENTIALS-400" in r.text and "otra-cosa-distinta" not in r.text
    assert f'value="{EMAIL}"' in r.text and 'name="password" type="password" value=""' in r.text
    assert _file() is None and len(sw.calls) == 1                         # un intento, sin reintentos


def test_datos_de_entrada_absurdos_no_salen_a_la_red(web, sw):
    for data in ({}, {"email": "no-es-un-correo", "password": "x"}, {"email": EMAIL, "password": ""},
                 {"email": EMAIL, "password": "p" * 600}, {"email": "a" * 400 + "@x.fr", "password": "x"}):
        assert web.post("/swile/entrar", data=data).status_code == 422
    assert web.post("/swile/codigo", data={}).status_code == 422
    assert web.post("/swile/codigo", data={"ticket": "inventado", "code": CODE}).status_code == 422
    assert sw.calls == []


def test_comprobacion_contra_robots_no_se_intenta_saltar(web, sw):
    sw.raw["token"] = html_response(403)
    r = web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 422 and "no intenta saltársela" in r.text and "SW-CAPTCHA-403" in r.text
    assert "challenge" not in r.text and len(sw.calls) == 1
    sw.raw["token"] = httpx.Response(401, json={"error": "invalid_token", "error_description": "Try again later"})
    r = web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 422 and "SW-TEMP_BLOCK-401" in r.text and "Try again" not in r.text


def test_demasiados_codigos_equivocados_obliga_a_empezar(web, sw):
    from app.routes import swile as rutas
    ticket = _ticket(web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD}).text)
    for _ in range(rutas.MAX_CODE_TRIES):
        r = web.post("/swile/codigo", data={"ticket": ticket, "code": "111111"})
        assert r.status_code == 422
    assert "Forma 1" in r.text                                          # ha vuelto a la pantalla principal
    assert web.post("/swile/codigo", data={"ticket": ticket, "code": CODE}).status_code == 422


def test_el_inicio_a_medias_caduca(web, sw, monkeypatch):
    from app.routes import swile as rutas
    ticket = _ticket(web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD}).text)
    real = rutas.time.monotonic
    monkeypatch.setattr(rutas.time, "monotonic", lambda: real() + rutas.TICKET_SECONDS + 5)
    r = web.post("/swile/codigo", data={"ticket": ticket, "code": CODE})
    assert r.status_code == 422 and "demasiado tiempo" in r.text and rutas._tickets == {}


# ───────────────────────── tokens: renovación y caducidad ─────────────────────────

def test_renueva_el_token_de_acceso_cuando_esta_a_punto_de_caducar(sw, monkeypatch):
    from app import swile_sync
    link()
    assert swile_sync.sync()["ok"] and len(sw.of("token")) == 1           # el de acceso aún vale: no se renueva
    old = _file()
    real = swile_sync._now
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(minutes=29))
    assert swile_sync.sync()["ok"]
    new = _file()
    assert len(sw.of("token")) == 2 and new["refresh_token"] != old["refresh_token"]
    assert sw.of("token")[1]["body"] == {"client_id": sw.of("token")[0]["body"]["client_id"],
                                         "grant_type": "refresh_token", "refresh_token": old["refresh_token"]}
    assert sw.of("wallets")[-1]["headers"]["authorization"] == "Bearer " + new["access_token"]


def test_si_swile_rechaza_el_token_de_acceso_se_renueva_una_vez(sw):
    from app import swile_sync
    link()
    sw.revoke_access_once = True
    report = swile_sync.sync()
    assert report["ok"] and len(sw.of("token")) == 2 and len(sw.of("wallets")) == 2


def test_renovacion_rechazada_caduca_y_vuelve_a_mano(web, sw, monkeypatch):
    from app import repo, swile_sync
    sw.operations = [op("1", 1, -800), op("9", 0, -500, parts=[part(-500, "AUTHORIZED")])]
    web.post("/swile/token", data={"token": PASTED})
    assert swile_sync.balance_keys() == {"swile"} and len(txs(pending=True)) == 1
    sw.refresh_valid.clear()                                               # Swile ha cerrado la sesión
    real = swile_sync._now
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(hours=7))
    report = swile_sync.sync()
    assert not report["ok"] and report["error_code"] == "INVALID_GRANT"
    assert report["error_ref"].startswith("SW-INVALID_GRANT")
    assert _file() is None and _state()["status"] == "caducada"
    assert repo.account("swile")["connection_status"] == "caducada" and swile_sync.balance_keys() == set()
    assert balance() == 9413 and len(txs(pending=False)) == 1              # lo importado se queda
    assert not swile_sync.due() and swile_sync.sync()["error_code"] == "SIN_CONEXION"
    home = web.get("/").text
    assert "La sesión de Swile ha caducado" in home and 'href="/ajustes/conexion/swile"' in home
    assert "Sesión caducada" in web.get("/ajustes").text
    saldos = web.get("/ajustes/saldos").text
    assert 'name="swile"' in saldos and "Lo fija Swile" not in saldos       # otra vez a mano
    hoja = web.get("/ajustes/conexion/swile").text
    assert "ha caducado" in hoja and "Volver a conectar Swile" in hoja and 'name="swile"' in hoja
    page = web.get("/swile").text
    assert "Forma 1" in page and "Sincronizar ahora" not in page
    # y se puede volver a conectar con otro token
    sw.refresh_valid.add(PASTED)
    r = web.post("/swile/token", data={"token": PASTED}, follow_redirects=False)
    assert r.status_code == 303 and _state()["status"] == "conectada"
    assert "La sesión de Swile ha caducado" not in web.get("/").text


# ───────────────────────── importación ─────────────────────────

def test_repetir_no_duplica_ni_pisa_lo_del_dueno(sw):
    from app import repo, swile_sync
    sw.operations = [op("1", 2, -950), op("2", 4, -1210), emission("3", 9)]
    link()
    first = swile_sync.sync()
    assert first["ok"] and first["first"] and (first["new"], first["known"]) == (3, 0)
    assert first["earliest"] == day(9) and first["history_from"] == day(9)
    gasto = next(t for t in txs() if t["amount_cents"] == -950)
    repo.update_transaction(gasto["id"], description="Pan de los lunes", category="ocio")
    again = swile_sync.sync()
    assert again["ok"] and not again["first"] and (again["new"], again["known"]) == (0, 3)
    rows = txs()
    assert len(rows) == 3
    mine = next(t for t in rows if t["id"] == gasto["id"])
    assert (mine["description"], mine["category"]) == ("Pan de los lunes", "ocio")
    sw.operations.append(op("4", 0, -700))
    assert swile_sync.sync()["new"] == 1 and len(txs()) == 4


def test_pendiente_y_luego_capturado(sw):
    from app import repo, swile_sync
    pend = op("5", 0, parts=[part(-1340, "AUTHORIZED")])
    sw.operations = [op("1", 3, -950), pend]
    link()
    report = swile_sync.sync()
    assert (report["new"], report["pending"]) == (1, 1)
    p = txs(pending=True)[0]
    assert p["external_id"] == "swp:" + pend["id"] and p["amount_cents"] == -1340 and p["category"] == "comida"
    assert repo.spend_total(account="swile", start=day(30)) == 950          # el pendiente no cuenta
    with pytest.raises(ValueError):
        repo.update_transaction(p["id"], description="x")
    assert swile_sync.sync()["pending"] == 1 and len(txs(pending=True)) == 1   # se sustituye, no se acumula
    pend["transactions"][0]["status"] = "CAPTURED"
    report = swile_sync.sync()
    assert (report["new"], report["pending"]) == (1, 0) and txs(pending=True) == []
    done = [t for t in txs() if t["external_id"] == "sw:" + pend["id"]]
    assert len(done) == 1 and done[0]["pending"] == 0
    assert repo.spend_total(account="swile", start=day(30)) == 950 + 1340


def test_reembolso_de_un_comercio_y_recarga_de_la_empresa(sw):
    from app import repo, swile_sync
    sw.operations = [op("1", 6, -2000, "Resto Inventado"),
                     op("2", 3, 2000, "Resto Inventado", icon="refund"),
                     emission("3", 1, 21500)]
    link()
    assert swile_sync.sync()["new"] == 3
    kinds = {t["kind"]: t for t in txs()}
    assert kinds["reembolso"]["amount_cents"] == 2000 and kinds["reembolso"]["category"] == "comida"
    assert kinds["reembolso"]["description"] == "Resto Inventado"
    assert kinds["ingreso"]["amount_cents"] == 21500 and kinds["ingreso"]["category"] is None
    assert repo.refunds_total(account="swile", start=day(30)) == 2000
    assert repo.income_total(account="swile", start=day(30)) == 21500


def test_marca_de_reembolso_dentro_del_pago_se_avisa_sin_inventar(sw):
    from app import swile_sync
    sw.operations = [op("1", 2, parts=[part(-1500, "REFUNDED", refundedAmount=1500)])]
    link()
    report = swile_sync.sync()
    assert report["new"] == 1 and report["refund_hints"] == 1
    assert [(t["kind"], t["amount_cents"]) for t in txs()] == [("gasto", -1500)]    # tal como viene, sin fila inventada


def test_pago_a_medias_con_la_tarjeta_solo_entra_la_parte_de_swile(web, sw):
    sw.operations = [op("1", 1, name="Reparto Inventado", parts=[part(-1300), part(-300, wallet="card")])]
    web.post("/swile/token", data={"token": PASTED})
    rows = txs()
    assert len(rows) == 1 and rows[0]["amount_cents"] == -1300
    assert rows[0]["note"].startswith("Pedido de 16,00 €: 13,00 € con Swile y 3,00 € con tu tarjeta")
    assert "a medias entre Swile y tu tarjeta" in web.get("/swile/informe").text
    assert web.get(f"/movimientos/{rows[0]['id']}").status_code == 200


def test_lo_que_no_es_de_los_tickets_de_comida_se_salta(web, sw):
    from app import swile_sync
    sw.operations = [
        op("1", 1, -950),
        op("2", 2, parts=[part(-4000, wallet="gift")]),                              # cartera de regalo
        op("3", 3, parts=[part(-1100, "DECLINED")], display="Error during the payment", icon="error"),
        op("4", 4, parts=[part(-2500, wallet="card")]),                              # entero con la tarjeta
        op("5", 5, parts=[part(-900, "EN_EL_LIMBO")]),                               # estado desconocido
        op("6", 6, parts=[part(-800), part(-800, "DECLINED")]),                      # un intento falló, otro no
        {"id": "sin-partes-000001", "date": "x"},
    ]
    web.post("/swile/token", data={"token": PASTED})
    assert sorted(t["amount_cents"] for t in txs()) == [-950, -800]
    report = swile_sync.last_report()
    assert report["skipped"] == {"rechazado": 1, "otra_cartera": 2, "moneda": 0, "estado": 1, "invalido": 1,
                                 "cero": 0, "antiguo": 0}
    assert report["skipped_statuses"] == ["EN_EL_LIMBO"]
    page = web.get("/swile/informe").text
    assert "EN_EL_LIMBO" in page and "rechazado o anulado" in page and "de otra cartera" in page


def test_lo_que_borra_el_dueno_no_vuelve(sw):
    from app import db, repo, swile_sync
    pend = op("7", 0, parts=[part(-600, "PENDING")])
    sw.operations = [op("1", 2, -950), op("2", 3, -1210), pend]
    link()
    swile_sync.sync()
    gone = next(t for t in txs() if t["amount_cents"] == -950)
    assert repo.delete_transaction(gone["id"])
    assert repo.delete_transaction(txs(pending=True)[0]["id"])
    assert balance() == 9413                                                # borrar no mueve el saldo que fija Swile
    with db.connect() as con:
        ignored = {r[0] for r in con.execute("SELECT external_id FROM bank_ignored")}
    assert ignored == {gone["external_id"], "swp:" + pend["id"]}
    report = swile_sync.sync()
    assert (report["new"], report["pending"], report["known"]) == (0, 0, 2)
    assert [t["amount_cents"] for t in txs()] == [-1210]


def test_lo_apuntado_a_mano_se_enlaza_no_se_duplica(sw):
    from app import repo, swile_sync
    a = repo.add_transaction("swile", 950, "Pan", when=day(3), kind="gasto", category="comida")
    b = repo.add_transaction("swile", 1210, "Compra", when=day(6), kind="gasto", external_id="manual:abc123")
    c = repo.add_transaction("swile", 21000, "Recarga", when=day(10), kind="ingreso")
    lejos = repo.add_transaction("swile", 777, "Otro día", when=day(20), kind="gasto")
    sw.operations = [op("1", 2, -950), op("2", 5, -1210), emission("3", 9), op("4", 4, -777), op("5", 1, -950)]
    link()
    report = swile_sync.sync()
    assert (report["adopted"], report["new"]) == (3, 2)
    rows = {t["id"]: t for t in txs()}
    assert len(rows) == 6
    assert rows[a]["external_id"] == "sw:" + sw.operations[0]["id"] and rows[a]["description"] == "Pan"
    assert rows[a]["raw_description"] and rows[a]["balance_applied"] is None
    assert rows[b]["external_id"] == "sw:" + sw.operations[1]["id"]
    assert rows[c]["external_id"] == "sw:" + sw.operations[2]["id"] and rows[c]["kind"] == "ingreso"
    assert rows[lejos]["external_id"] is None                               # a más de 3 días: no es el mismo
    again = swile_sync.sync()
    assert (again["adopted"], again["new"], again["known"]) == (0, 0, 5) and len(txs()) == 6


def test_la_regla_de_adopcion_es_la_del_banco():
    """Swile llama a bank_sync._adopt (privada). Si cambia de firma, este test avisa."""
    from app import bank_sync
    params = inspect.signature(bank_sync._adopt).parameters
    assert list(params)[:4] == ["con", "row", "acc_id", "ident16"]
    assert all(p.default is not inspect.Parameter.empty for p in list(params.values())[4:])


def test_sin_la_funcion_del_banco_no_se_rompe(sw, monkeypatch):
    from app import bank_sync, repo, swile_sync
    monkeypatch.setattr(bank_sync, "_adopt", lambda con, row: True)          # otra firma
    repo.add_transaction("swile", 950, "Pan", when=day(2), kind="gasto")
    sw.operations = [op("1", 2, -950)]
    link()
    report = swile_sync.sync()
    assert report["ok"] and report["new"] == 1                              # no adopta, pero importa


def test_historial_por_paginas_y_tope_de_dos_anos(sw, monkeypatch):
    from app import swile, swile_sync
    monkeypatch.setattr(swile, "OPERATIONS_PER_PAGE", 3)
    sw.operations = [op(str(n), n * 100, -500 - n) for n in range(1, 10)]    # 100, 200 … 900 días atrás
    link()
    report = swile_sync.sync()
    assert report["ok"] and report["new"] == 7 and report["skipped"]["antiguo"] == 2 and not report["incomplete"]
    assert report["pages"] == 3 and report["earliest"] == day(700)           # no sigue más allá de los dos años
    assert sw.of("operations")[0]["params"].get("before") is None
    assert sw.of("operations")[1]["params"]["before"]
    # las siguientes solo miran lo reciente
    sw.calls.clear()
    sw.operations.append(op("50", 1, -321))
    report = swile_sync.sync()
    assert report["new"] == 1 and report["pages"] == 1 and len(sw.of("operations")) == 1


def test_cursor_que_no_avanza_se_corta(sw):
    from app import swile_sync
    row = op("1", 1, -500)
    sw.raw["operations"] = httpx.Response(200, json={"items": [row], "hasMore": True, "nextCursor": row["date"]})
    link()
    report = swile_sync.sync()
    assert report["ok"] and report["incomplete"] and report["pages"] == 2 and report["new"] == 1


def test_sin_operaciones_empieza_desde_hoy(web, sw):
    web.post("/swile/token", data={"token": PASTED})
    page = web.get("/swile/informe").text
    assert "empieza a contar desde hoy" in page and balance() == 9413 and txs() == []


def test_cartera_archivada_y_cartera_de_regalo_no_cuentan(sw):
    from app import swile_sync
    sw.wallets = [wallet(111, archived="2026-01-01T00:00:00Z"), wallet(5000, "gift", GIFT_ID), wallet(7777)]
    link()
    assert swile_sync.sync()["balance_cents"] == 7777 and balance() == 7777


# ───────────────────────── unidades dudosas: mejor nada que mal ─────────────────────────

def test_saldo_con_unidades_dudosas_no_se_toca(web, sw):
    from app import repo, swile_sync
    repo.set_balance("swile", 1234)
    sw.wallets = [wallet(94, currency={"iso3": "EUR", "symbol": "€"})]       # ¿94 € o 94 céntimos?
    sw.operations = [op("1", 1, -950)]
    web.post("/swile/token", data={"token": PASTED})
    report = swile_sync.last_report()
    assert report["ok"] and report["balance_cents"] is None and report["balance_problem"] == "unidades"
    assert balance() == 1234 and len(txs()) == 1 and swile_sync.balance_keys() == set()
    assert "SW-UNITS-200-saldo" in web.get("/swile/informe").text
    assert 'name="swile"' in web.get("/ajustes/saldos").text                # el saldo lo sigue poniendo el dueño
    assert "lo sigues poniendo tú" in web.get("/swile").text


def _zero_decimals(o):
    o["transactions"][0]["amount"]["currency"]["decimalPosition"] = 0
    return o


@pytest.mark.parametrize("make", [
    lambda: [op("1", 1, parts=[part(-9.5)])],                                 # euros con decimales
    lambda: [op("1", 1, parts=[part("-950")])],                               # texto
    lambda: [op(str(n), n, -(5 + n)) for n in range(1, 7)],                    # todos por debajo de 1 €: serán euros
    lambda: [_zero_decimals(op("1", 1, -950))],                               # la moneda dice «sin decimales»
])
def test_importes_con_unidades_dudosas_no_se_importa_nada(web, sw, make):
    from app import repo, swile_sync
    repo.set_balance("swile", 1234)
    sw.operations = make()
    r = web.post("/swile/token", data={"token": PASTED})
    assert r.status_code == 200 and "No se ha importado nada" in r.text and "SW-UNITS-200" in r.text
    assert txs() == [] and balance() == 1234
    assert _state()["status"] == "error" and swile_sync.balance_keys() == set() and not swile_sync.due()
    assert "ha fallado" in web.get("/").text


# ───────────────────────── Swile cambia su web ─────────────────────────

@pytest.mark.parametrize("kind, make, ref", [
    ("wallets", lambda: httpx.Response(200, json={"data": []}), "SW-SHAPE-200-wallets"),
    ("wallets", lambda: httpx.Response(200, json=[1, 2]), "SW-SHAPE-200-wallets"),
    ("wallets", lambda: html_response(200), "SW-NOT_JSON-200-wallets"),
    ("wallets", lambda: html_response(403), "SW-CHALLENGE-403"),
    ("wallets", lambda: httpx.Response(404, text="Cannot GET /api/wallets/get-wallets"), "SW-NOT_FOUND-404"),
    ("wallets", lambda: httpx.Response(200, json={"wallets": [wallet(5000, "gift", GIFT_ID)]}), "SW-NO_WALLET-200"),
    ("operations", lambda: httpx.Response(200, json={"operations": []}), "SW-SHAPE-200-operaciones"),
    ("operations", lambda: html_response(200), "SW-NOT_JSON-200-operaciones"),
    ("operations", lambda: httpx.Response(403, json={"message": "Forbidden"}), "SW-FORBIDDEN-403"),
    ("operations", lambda: httpx.Response(302, headers={"location": "https://otro.example/"}), "SW-REDIRECT-302"),
])
def test_si_swile_cambia_error_claro_y_vuelta_a_mano(web, sw, kind, make, ref):
    from app import repo, swile_sync
    sw.operations = [op("1", 3, -950)]
    web.post("/swile/token", data={"token": PASTED})
    assert balance() == 9413 and len(txs()) == 1
    sw.wallets = [wallet(1)]
    sw.operations.append(op("2", 0, -100))
    sw.raw[kind] = make                                                      # una respuesta nueva cada vez
    r = web.post("/swile/sincronizar")
    assert r.status_code == 200 and "No se ha importado nada" in r.text and ref in r.text
    assert "challenge" not in r.text and "Cannot GET" not in r.text
    assert balance() == 9413 and len(txs()) == 1                             # nada a medias
    st = _state()
    assert st["status"] == "error" and st["last_error_ref"] == ref and _file() is not None
    assert repo.account("swile")["connection_status"] == "conectada"        # el fichero sigue; no ha caducado
    assert swile_sync.balance_keys() == set() and not swile_sync.due()       # a mano, y sin insistir sola
    for path in ("/", "/swile", "/ajustes", "/ajustes/saldos", "/ajustes/conexion/swile", "/movimientos"):
        assert web.get(path).status_code == 200
    assert ref in web.get("/swile").text and "Sincronizar ahora" in web.get("/swile").text
    assert "La última sincronización con Swile ha fallado" in web.get("/").text
    assert 'name="swile"' in web.get("/ajustes/saldos").text
    # cuando Swile vuelve a contestar bien, una sincronización a mano lo arregla
    sw.raw[kind] = None
    assert swile_sync.sync()["ok"] and _state()["status"] == "conectada" and balance() == 1


def test_fallo_pasajero_sigue_conectada_y_espera(sw, monkeypatch):
    from app import swile_sync
    link()
    assert swile_sync.sync()["ok"]
    real = swile_sync._now
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(hours=7))
    assert swile_sync.due()
    sw.fail["wallets"] = [httpx.Response(503, text="mantenimiento")]
    report = swile_sync.sync()
    assert not report["ok"] and report["error_code"] == "SERVER"
    assert _state()["status"] == "conectada" and swile_sync.balance_keys() == {"swile"} and not swile_sync.due()
    assert swile_sync.home_warning() is None
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(hours=7) + swile_sync.RETRY_WAIT
                        + timedelta(minutes=1))
    assert swile_sync.due()
    sw.fail["operations"] = [httpx.Response(429, json={"message": "slow down"})]
    assert swile_sync.sync()["error_code"] == "RATE_LIMIT" and not swile_sync.due()
    after = datetime.fromisoformat(_state()["next_sync_after"])
    assert after - swile_sync._now() > timedelta(hours=5)
    sw.raise_timeout = True
    assert swile_sync.sync()["error_code"] == "TIMEOUT" and _state()["status"] == "conectada"


def test_fallo_a_medias_no_deja_nada(sw, monkeypatch):
    from app import swile_sync
    sw.operations = [op("1", 1, -950), op("2", 2, -1210)]
    link()
    real = swile_sync._insert
    calls = []

    def roto(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disco lleno")
        return real(*args)

    monkeypatch.setattr(swile_sync, "_insert", roto)
    report = swile_sync.sync()
    assert not report["ok"] and report["error_code"] == "INTERNO" and txs() == [] and balance() == 0


def test_una_sola_sincronizacion_a_la_vez(sw):
    from app import swile_sync
    link()
    assert swile_sync._lock.acquire(blocking=False)
    try:
        report = swile_sync.sync(blocking=False)
    finally:
        swile_sync._lock.release()
    assert report["error_code"] == "OCUPADO" and sw.of("wallets") == []


# ───────────────────────── ciclo de vida ─────────────────────────

def test_cada_seis_horas_como_mucho_y_nunca_en_los_tests(sw, monkeypatch):
    from app import swile_sync
    assert not swile_sync.scheduler_allowed() and swile_sync.start_scheduler() is False
    assert swile_sync._thread is None
    assert not swile_sync.due() and swile_sync.run_due() is None             # sin conectar no hay nada que hacer
    link()
    assert swile_sync.due()                                                  # recién conectada, sin sincronizar
    assert swile_sync.run_due()["ok"] and not swile_sync.due() and swile_sync.run_due() is None
    real = swile_sync._now
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(hours=5, minutes=59))
    assert not swile_sync.due()
    monkeypatch.setattr(swile_sync, "_now", lambda: real() + timedelta(hours=6, minutes=1))
    assert swile_sync.due() and swile_sync.run_due()["ok"]


def test_la_app_arranca_y_para_el_planificador_de_swile():
    import app.main as main
    source = inspect.getsource(main.lifespan)
    assert "swile_sync.start_scheduler()" in source and "swile_sync.stop_scheduler()" in source


def test_desconectar_borra_el_fichero_y_vuelve_a_mano(web, sw):
    from app import repo, swile_sync
    sw.operations = [op("1", 1, -950), op("2", 0, parts=[part(-400, "AUTHORIZED")])]
    web.post("/swile/token", data={"token": PASTED})
    assert swile_sync.token_path().exists() and len(txs()) == 2
    r = web.post("/swile/desconectar", follow_redirects=False)
    assert r.status_code == 303
    assert not swile_sync.token_path().exists() and _state() == {} and swile_sync.last_report() is None
    acc = repo.account("swile")
    assert (acc["connection"], acc["connection_status"]) == ("swile", "sin_conectar")
    assert [t["amount_cents"] for t in txs()] == [-950]                      # lo asentado se queda; el pendiente no
    assert swile_sync.balance_keys() == set() and not swile_sync.connected()
    assert "Manual" in web.get("/ajustes").text
    assert web.post("/swile/sincronizar", follow_redirects=False).headers["location"].startswith("/swile?")
    assert web.post("/swile/desconectar", follow_redirects=False).status_code == 303


def test_ajustes_dice_la_verdad(web, sw):
    from app import repo
    assert "Conectar Swile" in web.get("/ajustes/conexion/swile").text
    saldos = web.get("/ajustes/saldos").text
    assert 'name="swile"' in saldos and "Lo fija Swile" not in saldos
    sw.operations = [op("1", 1, -950)]
    web.post("/swile/token", data={"token": PASTED})
    saldos = web.get("/ajustes/saldos").text
    assert "Lo fija Swile" in saldos and 'name="swile"' not in saldos
    hoja = web.get("/ajustes/conexion/swile").text
    assert "Conectada" in hoja and "lo fija Swile" in hoja and 'name="swile"' not in hoja and 'name="allowance"' in hoja
    # lo que se escriba a mano para Swile se ignora mientras lo fija Swile
    web.post("/ajustes/saldos", data={"swile": "1,00", "revolut": "20,00"})
    assert balance() == 9413
    r = web.post("/ajustes/conexion/swile", data={"swile": "1,00", "allowance": "230,00"}, follow_redirects=False)
    assert r.status_code == 303 and balance() == 9413
    assert repo.get_cents("swile_monthly_cents") == 23000
    assert "Sincronizado" in web.get("/ajustes").text


def test_con_datos_de_ejemplo_no_se_conecta(client):
    from app import repo, swile, swile_sync
    from tests.test_swile_fake import FakeSwile
    fake = FakeSwile()
    swile.set_transport(fake.transport())
    try:
        assert repo.has_demo()
        page = client.get("/swile").text
        assert "hay que borrarlos antes" in page and 'action="/swile/token"' not in page
        for path, data in (("/swile/token", {"token": PASTED}),
                           ("/swile/entrar", {"email": EMAIL, "password": PASSWORD})):
            r = client.post(path, data=data)
            assert r.status_code == 422 and "Hay datos de ejemplo cargados" in r.text
        with pytest.raises(ValueError):
            swile_sync.connect_with_refresh_token(PASTED)
        assert fake.calls == [] and not swile_sync.token_path().exists() and swile_sync.run_due() is None
    finally:
        swile.set_transport(None)


def test_datos_de_ejemplo_cargados_despues_de_conectar(web, sw):
    from app import seed, swile_sync
    web.post("/swile/token", data={"token": PASTED})
    seed.load_demo()
    report = swile_sync.sync()
    assert not report["ok"] and report["error_code"] == "DEMO" and _state()["status"] == "conectada"
    assert "Borrar datos de ejemplo" in web.get("/swile/informe").text


# ───────────────────────── secretos ─────────────────────────

def test_ningun_secreto_en_paginas_registros_ni_base_de_datos(web, sw, caplog, db_path):
    from app import swile_sync
    caplog.set_level(logging.DEBUG)
    sw.operations = [op("1", 1, -950), op("2", 2, parts=[part(-1300), part(-300, wallet="card")])]
    pages = [web.post("/swile/entrar", data={"email": EMAIL, "password": PASSWORD})]
    ticket = _ticket(pages[0].text)
    pages.append(web.post("/swile/codigo", data={"ticket": ticket, "code": "999999"}))
    pages.append(web.post("/swile/codigo", data={"ticket": ticket, "code": CODE}))
    pages.append(web.post("/swile/sincronizar"))
    web.post("/swile/desconectar")
    pages.append(web.post("/swile/token", data={"token": PASTED}))
    sw.raw["wallets"] = html_response(403)
    pages.append(web.post("/swile/sincronizar"))
    sw.raw["wallets"] = None
    sw.refresh_valid.clear()
    saved = _file()
    saved["expires_at"] = "2000-01-01T00:00:00+00:00"
    swile_sync._write_tokens(saved)
    pages.append(web.post("/swile/sincronizar"))
    assert _state()["status"] == "caducada"
    for path in ("/", "/swile", "/swile/informe", "/ajustes", "/ajustes/saldos", "/ajustes/conexion/swile",
                 "/movimientos", "/movimientos?cuenta=swile"):
        pages.append(web.get(path))
    secrets = {s for s in sw.secrets() | {saved["access_token"], saved["refresh_token"], ticket} if s}
    assert len(secrets) >= 8
    text = "\n".join(p.text + str(p.headers) + str(p.url) + "".join(str(h.headers) for h in p.history)
                     for p in pages[1:])                                    # la 1.ª lleva el ticket en su formulario
    text += pages[0].text.replace(ticket, "")
    text += caplog.text + "".join(str(r.args) for r in caplog.records)
    con = sqlite3.connect(db_path)
    text += "\n".join(con.iterdump())
    con.close()
    for secret in secrets - {ticket}:
        assert secret not in text, secret[:6]
    assert ticket not in caplog.text and EMAIL not in caplog.text


def test_el_fichero_de_tokens_no_va_a_git():
    from pathlib import Path
    from app import db, swile_sync
    ignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").split()
    assert swile_sync.TOKEN_FILE in ignore and "data/" in ignore
    assert swile_sync.token_path().parent == db.db_path().parent


def test_fichero_de_tokens_roto_es_como_no_tenerlo(sw):
    from app import swile_sync
    link()
    swile_sync.token_path().write_text("{esto no es json", encoding="utf-8")
    assert not swile_sync.has_tokens() and swile_sync.status_view()["state"] == "caducada"
    assert swile_sync.sync()["error_code"] == "SIN_CONEXION" and swile_sync.balance_keys() == set()


def test_las_paginas_sueltas_existen_sin_conexion(web, sw):
    r = web.get("/swile")
    assert r.status_code == 200 and 'id="view"' in r.text
    for text in ("No es una conexión oficial", "Puede dejar de funcionar cualquier día", "Solo lectura",
                 "no lo autorizan expresamente", "Todavía no está probado con Swile de verdad", "lunchr:rt",
                 "SW-", "Sin confirmar"):
        assert text in r.text, text
    r = web.get("/swile/informe", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/swile?")


def test_el_saldo_en_euros_con_decimal_position_cero_se_lee():
    """Lo que manda la web real: saldo en euros con decimales y decimalPosition 0."""
    from app import swile

    def cents(value, position):
        return swile.wallet_cents({"value": value, "currency": {"iso3": "EUR", "decimalPosition": position}})

    assert cents(12.34, 0) == (1234, "")
    assert cents(25, 0) == (2500, "")
    assert cents(1234, 2) == (1234, "")
    assert cents(12.345, 0) == (None, "unidades")
    assert cents(12.5, 2) == (None, "unidades")
