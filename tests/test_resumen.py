import pytest

def test_resumen_demo(client):
    r = client.get("/resumen")
    assert r.status_code == 200 and 'id="view"' in r.text and "Pregunta a Hucha" in r.text
    for q in ("2026-12-14", "2026-12-01", "basura", "2099-01-01", "1900-01-01", "0001-01-01"):
        assert client.get(f"/resumen?semana={q}").status_code == 200


def test_resumen_vacio(empty_db):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        r = c.get("/resumen")
        assert r.status_code == 200 and "No hay gastos" in r.text


# ───────────────────────── resumen escrito por Claude (simulado) ─────────────────────────
import json as _json
from datetime import date as _date, timedelta as _td

from app import db as _db, repo as _repo
from app.routes import resumen as _resumen
from tests.claude_fake import KEY, connection_error, fake_claude, set_key, status_error  # noqa: F401,E402


def _monday():
    t = _date.today()
    return (t - _td(days=t.weekday())).isoformat()


def _stored():
    with _db.connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM weekly_summaries")]


def test_get_nunca_llama_a_claude(client, fake_claude):
    set_key()
    r = client.get("/resumen")
    assert r.status_code == 200
    assert "Escribir con Claude" in r.text and "Escrito por Claude" not in r.text
    assert KEY not in r.text
    client.get(f"/resumen?semana={_monday()}")
    assert fake_claude.calls == []


def test_sin_clave_ni_boton(client, fake_claude):
    assert "Escribir con Claude" not in client.get("/resumen").text
    r = client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"] and "kind=aviso" in r.headers["location"]
    assert fake_claude.calls == [] and _stored() == []


def test_desactivado_y_offline(client, fake_claude, monkeypatch):
    set_key()
    _repo.set_setting("ai_weekly_summary", "0")
    assert "Escribir con Claude" not in client.get("/resumen").text
    client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    _repo.set_setting("ai_weekly_summary", "1")
    monkeypatch.setenv("HUCHA_OFFLINE", "1")
    assert "Escribir con Claude" not in client.get("/resumen").text
    client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    assert fake_claude.calls == [] and _stored() == []


def test_escribe_guarda_y_hash(client, fake_claude):
    set_key()
    fake_claude.replies = ["**Esta semana** llevas 120,00 € gastados.\n- Sobre todo en comida."]
    r = client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    assert r.status_code == 303 and "kind=" not in r.headers["location"]
    rows = _stored()
    assert len(rows) == 1 and rows[0]["week_start"] == _monday()
    assert rows[0]["text"] == "Esta semana llevas 120,00 € gastados. Sobre todo en comida."
    assert rows[0]["model"] == "claude-prueba" and len(rows[0]["figures_hash"]) == 64
    p = fake_claude.requests()[0]
    assert p["model"] == "claude-sonnet-5-5"
    sent = _json.dumps(p, ensure_ascii=False)
    # Solo agregados: sin IBAN, sin movimientos sueltos, sin la clave, sin saldos
    assert KEY not in sent and "FR76" not in sent and "Mamá" not in sent and "saldo" not in sent.lower()
    assert "por_categoria" in sent and "gasto_mas_grande" in sent
    page = client.get("/resumen").text
    assert "Escrito por Claude" in page and "Volver a escribir" in page
    assert "Esta semana llevas 120,00 €" in page and "han cambiado" not in page
    assert len(fake_claude.requests()) == 1                         # el GET no ha llamado
    # Cambian las cifras: aviso discreto, sin llamada automática
    _repo.add_transaction("revolut", 999, "Tienda nueva", when=_date.today(), kind="gasto")
    page = client.get("/resumen").text
    assert "han cambiado" in page and len(fake_claude.requests()) == 1
    # Volver a escribir sustituye el texto
    fake_claude.replies = ["Texto nuevo de la semana, corto."]
    client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    rows = _stored()
    assert len(rows) == 1 and rows[0]["text"] == "Texto nuevo de la semana, corto."
    assert "han cambiado" not in client.get("/resumen").text


def test_texto_largo_se_corta(client, fake_claude):
    set_key()
    fake_claude.replies = ["Frase corta. " * 200]
    client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    text = _stored()[0]["text"]
    assert len(text) <= _resumen.MAX_SUMMARY and text.endswith(".")


@pytest.mark.parametrize("reply", ["", connection_error(), status_error("AuthenticationError", 401)])
def test_fallo_toast_y_texto_local(client, fake_claude, reply, caplog):
    set_key()
    fake_claude.replies = [reply]
    r = client.post("/resumen/claude", data={"semana": _monday()}, follow_redirects=False)
    assert r.status_code == 303 and "kind=error" in r.headers["location"]
    assert _stored() == []
    page = client.get("/resumen").text
    assert "Escribir con Claude" in page and "Escrito por Claude" not in page
    assert KEY not in caplog.text and "detalle interno" not in r.headers["location"]


@pytest.mark.parametrize("semana", ["", "basura", "1900-01-01", "2026-13-40", "9" * 400])
def test_semana_invalida_422(client, fake_claude, semana):
    set_key()
    r = client.post("/resumen/claude", data={"semana": semana})
    assert r.status_code == 422 and 'id="view"' in r.text and "no es válida" in r.text
    assert fake_claude.calls == []


def test_semana_pasada(client, fake_claude):
    set_key()
    prev = (_date.fromisoformat(_monday()) - _td(days=7)).isoformat()
    fake_claude.replies = ["La semana pasada gastaste algo."]
    r = client.post("/resumen/claude", data={"semana": prev}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/resumen?semana={prev}")
    assert _stored()[0]["week_start"] == prev
    assert "Escrito por Claude" in client.get(f"/resumen?semana={prev}").text
    assert "Escrito por Claude" not in client.get("/resumen").text


# ───────────────────────── resumen por día ─────────────────────────
import re as _re

from fastapi.testclient import TestClient as _TestClient


def _hoy():
    return _date.today()


def _lunes_pasado():
    return _date.fromisoformat(_monday()) - _td(days=7)


def _enlaces(page: str) -> list[str]:
    return _re.findall(r'<a href="(\?semana=[^"]+)" id="res-d-', page)


def _detalle(page: str) -> str:
    """El trozo de la página con el detalle del día ('' si no hay ninguno elegido)."""
    m = _re.search(r'<section[^>]*aria-labelledby="res-dia">(.*?)</section>', page, _re.S)
    return m.group(1) if m else ""


def _pagina(c, semana, dia=None) -> str:
    r = c.get(f"/resumen?semana={semana.isoformat()}" + (f"&dia={dia.isoformat()}" if dia else ""))
    assert r.status_code == 200
    return r.text


def test_cada_dia_es_un_enlace_y_hoy_sale_elegido(client):
    page = client.get("/resumen").text
    links = _enlaces(page)
    lunes = _date.fromisoformat(_monday())
    assert links == [f"?semana={lunes.isoformat()}&amp;dia={(lunes + _td(days=i)).isoformat()}" for i in range(7)]
    assert page.count('aria-current="true"') == 1
    assert _re.search(rf'id="res-d-{_hoy().isoformat()}"[^>]*is-selected[^>]*aria-current="true"', page)
    assert 'role="img"' not in page and "Toca un día" not in page
    assert _detalle(page) and "Hoy, " in _detalle(page)


def test_semana_pasada_sin_dia_elegido(client):
    page = _pagina(client, _lunes_pasado())
    assert len(_enlaces(page)) == 7 and 'aria-current="true"' not in page
    assert _detalle(page) == "" and "Toca un día para ver en qué gastaste." in page
    # Elegir uno: la dirección lleva semana y día, y la navegación de semanas sigue estando
    dia = _lunes_pasado() + _td(days=2)
    page = _pagina(client, _lunes_pasado(), dia)
    assert _re.search(rf'id="res-d-{dia.isoformat()}"[^>]*aria-current="true"', page)
    assert page.count('aria-current="true"') == 1 and "Toca un día" not in page
    assert 'aria-label="Semana anterior"' in page and 'aria-label="Semana siguiente"' in page


@pytest.mark.parametrize("dia", ["basura", "", "2026-13-40", "0001-01-01", "9" * 300, "2099-01-01", "1999-12-31"])
def test_dia_raro_no_rompe(client, dia):
    r = client.get(f"/resumen?semana={_lunes_pasado().isoformat()}&dia={dia}")
    assert r.status_code == 200 and 'aria-current="true"' not in r.text     # un día de otra semana no vale
    r = client.get(f"/resumen?dia={dia}")
    assert r.status_code == 200 and r.text.count('aria-current="true"') == 1      # semana en curso: hoy


def test_el_detalle_del_dia_cuadra_con_su_barra(empty_db):
    lunes = _lunes_pasado()
    dia = lunes + _td(days=1)
    _repo.add_transaction("revolut", 1230, "Frutería Inventada", when=dia, kind="gasto", category="comida")
    _repo.add_transaction("boursobank", 500, "Billete de tren falso", when=dia, kind="gasto", category="transporte")
    _repo.add_transaction("revolut", 200, "Devolución Frutería Inventada", when=dia, kind="reembolso", category="comida")
    _repo.add_transaction("boursobank", 150000, "Ingreso que no cuenta", when=dia, kind="ingreso")
    _repo.add_transfer("boursobank", "revolut", 4500, when=dia, description="Traspaso semanal")
    pid = _repo.add_transaction("revolut", 999, "Compra aún pendiente", when=dia, kind="gasto", adjust_balance=False)
    with _db.connect() as con:
        con.execute("UPDATE transactions SET pending = 1 WHERE id = ?", (pid,))
    _repo.add_transaction("revolut", 4000, "Compra de otro día", when=dia + _td(days=1), kind="gasto")

    w = _resumen._week(lunes, dia.isoformat())
    barra = next(b for b in w["bars"] if b["day"] == dia)
    d = w["dia"]
    assert barra["cents"] == d["spent"] == 1530 == _repo.spend_breakdown(dia, dia)["spent_cents"]
    assert (d["gross"], d["refunds"], d["sobra"], d["cats_gap"], d["otros"], d["pendientes"]) == (1730, 200, 0, 0, 2, 1)
    # Lo que se lista (sin los pendientes) suma exactamente la cifra
    firmes = [t for t in d["rows"] if not t["pending"]]
    assert sum(-t["amount_cents"] for t in firmes) == d["spent"]
    assert {c["key"]: c["spent_cents"] for c in d["cats"]} == {"comida": 1030, "transporte": 500}

    with _TestClient(_app()) as c:
        det = _detalle(_pagina(c, lunes, dia))
    assert "15,30\xa0€" in det or "15,30 €" in det
    assert "Incluye −2,00" in det
    for texto in ("Frutería Inventada", "Billete de tren falso", "Devolución Frutería Inventada", "Compra aún pendiente",
                  "Pendiente", "aún no cuenta", "no cuenta en el total", "Comida", "Transporte"):
        assert texto in det, texto
    for texto in ("Ingreso que no cuenta", "Traspaso semanal", "Compra de otro día"):
        assert texto not in det, texto
    assert "2 movimientos que no son gasto" in det
    # Cada fila abre la hoja del movimiento
    assert det.count('data-sheet="/movimientos/') == 4


def _app():
    from app.main import app
    return app


def test_dia_con_mas_reembolso_que_gasto_lo_explica(empty_db):
    lunes = _lunes_pasado()
    dia = lunes + _td(days=3)
    _repo.add_transaction("revolut", 1000, "Café de mentira", when=dia, kind="gasto", category="comida")
    _repo.add_transaction("revolut", 4500, "Devolución Zapatos Falsos", when=dia, kind="reembolso", category="ropa")
    _repo.add_transaction("revolut", 6000, "Zapatos Falsos", when=lunes, kind="gasto", category="ropa")
    w = _resumen._week(lunes, dia.isoformat())
    assert w["dia"]["spent"] == 0 == next(b for b in w["bars"] if b["day"] == dia)["cents"]
    assert w["dia"]["sobra"] == 3500 and w["dia"]["cats_gap"] == 1000
    with _TestClient(_app()) as c:
        det = _detalle(_pagina(c, lunes, dia))
    assert "Un día no baja de 0" in det and "35,00" in det and "restan del total de la semana" in det
    assert "Las categorías suman más que el total" in det
    assert "Café de mentira" in det and "Devolución Zapatos Falsos" in det


def test_dia_vacio_una_linea(empty_db):
    lunes = _lunes_pasado()
    _repo.add_transaction("boursobank", 90000, "Solo un ingreso", when=lunes, kind="ingreso")
    with _TestClient(_app()) as c:
        det = _detalle(_pagina(c, lunes, lunes + _td(days=4)))
        assert "No gastaste nada ese día." in det and "<ul" not in det
        det = _detalle(_pagina(c, lunes, lunes))
        assert "No gastaste nada ese día." in det and "otro movimiento que no es gasto" in det and "<ul" not in det
        hoy = _detalle(c.get("/resumen").text)
        assert "Hoy no has gastado nada por ahora." in hoy
        if _hoy().weekday() < 6:
            manana = _detalle(_pagina(c, _date.fromisoformat(_monday()), _hoy() + _td(days=1)))
            assert "Ese día todavía no ha llegado." in manana


def test_barras_y_detalle_cuadran_con_los_datos_de_ejemplo(client):
    lunes = _date.fromisoformat(_monday())
    for semanas in range(0, 6):
        start = lunes - _td(days=7 * semanas)
        for i in range(7):
            w = _resumen._week(start, (start + _td(days=i)).isoformat())
            d, barra = w["dia"], w["bars"][i]
            assert barra["selected"] and d["day"] == barra["day"] and d["spent"] == barra["cents"]
            firmes = [t for t in d["rows"] if not t["pending"]]
            assert max(0, sum(-t["amount_cents"] for t in firmes)) == d["spent"]


def test_escribir_con_claude_vuelve_al_mismo_dia(client, fake_claude):
    set_key()
    lunes = _lunes_pasado()
    dia = lunes + _td(days=2)
    page = _pagina(client, lunes, dia)
    assert f'name="dia" value="{dia.isoformat()}"' in page
    fake_claude.replies = ["Una semana tranquila, sin sorpresas."]
    r = client.post("/resumen/claude", data={"semana": lunes.isoformat(), "dia": dia.isoformat()}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/resumen?semana={lunes.isoformat()}&dia={dia.isoformat()}")
    for raro in ("basura", "2099-01-01", "9" * 300):
        r = client.post("/resumen/claude", data={"semana": lunes.isoformat(), "dia": raro}, follow_redirects=False)
        assert r.status_code == 303 and "dia=" not in r.headers["location"]


def test_dia_con_solo_un_reembolso(empty_db):
    lunes = _lunes_pasado()
    dia = lunes + _td(days=5)
    _repo.add_transaction("revolut", 6000, "Abrigo Inventado", when=lunes, kind="gasto", category="ropa")
    _repo.add_transaction("revolut", 6000, "Devolución Abrigo Inventado", when=dia, kind="reembolso", category="ropa")
    with _TestClient(_app()) as c:
        page = _pagina(c, lunes, dia)
    det = _detalle(page)
    assert "no hay gastos, solo 60,00" in det and "restan del total de la semana" in det
    assert "Devolución Abrigo Inventado" in det and "No gastaste nada" not in det
    assert _resumen._week(lunes, dia.isoformat())["total"] == 0
