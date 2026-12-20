"""Sincronizar todo desde Inicio (tirar hacia abajo / «Actualizar»): la ruta, el estado, el mínimo
entre tandas, nunca dos a la vez, el fallo de una fuente sin parar a las demás, lo que NO se
llama, y los ganchos del HTML. Bancos y Swile son los de mentira; todo es inventado."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import anonymous
from tests.test_banco_fake import BOURSO, REVOLUT, days_ago, eb, session_response, tx  # noqa: F401
from tests.test_banco_sync import B, R, link
from tests.test_swile_fake import link as swile_link
from tests.test_swile_fake import op, sw  # noqa: F401

APP = {"X-Requested-With": "Hucha"}


@pytest.fixture()
def sinc(monkeypatch):
    """El módulo, sin tanda guardada y como si Hucha tuviera red (los tests corren con HUCHA_OFFLINE)."""
    from app.routes import sincronizar
    sincronizar.reset()
    monkeypatch.setattr(sincronizar, "offline", lambda: False)
    yield sincronizar
    sincronizar.reset()


@pytest.fixture()
def web(eb, sinc):  # noqa: F811
    from app.main import app
    with TestClient(app) as c:
        yield c


def conectar_bancos(eb):  # noqa: F811
    """Los dos bancos conectados y con una primera importación ya hecha (como tras conectarlos)."""
    from app import bank_sync
    eb.set_balance(B, "100.00")
    eb.set_balance(R, "40.00")
    eb.transactions[B] = [tx("b1", "10.00", days_ago(5), name="Panaderia Inventada")]
    eb.transactions[R] = [tx("r1", "3.00", days_ago(4), name="Cafe Inventado")]
    link("boursobank")
    link("revolut")
    assert bank_sync.sync("boursobank", first=True)["ok"] and bank_sync.sync("revolut", first=True)["ok"]
    eb.calls.clear()


def lanzar(web, sinc):
    r = web.post("/sincronizar/todo", headers=APP)
    assert r.status_code == 200, r.text
    assert sinc.wait()
    return r.json()


def estado(web):
    r = web.get("/sincronizar/estado", headers=APP)
    assert r.status_code == 200
    return r.json()


# ───────────────────────── la tanda ─────────────────────────

def test_una_peticion_sincroniza_todo_lo_conectado_y_el_estado_lo_cuenta(web, eb, sw, sinc):  # noqa: F811
    from app import swile_sync
    conectar_bancos(eb)
    swile_link()
    sw.operations = [op("s1", 2, -850)]
    eb.transactions[R].append(tx("r2", "7.50", days_ago(0), name="Kiosco Inventado"))
    eb.set_balance(R, "32.50")

    first = lanzar(web, sinc)
    assert first["started"] is True and first["reason"] == "" and first["run"] == 1

    st = estado(web)
    assert st["running"] is False and st["run"] == 1
    assert {k: a["state"] for k, a in st["accounts"].items()} == {"revolut": "done", "swile": "done", "boursobank": "done"}
    rev = st["accounts"]["revolut"]
    assert rev["new"] == 1 and rev["balance_cents"] == 3250 and rev["whole"] == "32" and rev["dec"] == ",50 €"
    assert st["accounts"]["boursobank"]["new"] == 0 and st["accounts"]["boursobank"]["balance_cents"] == 10000
    assert st["accounts"]["swile"]["new"] == 1 and st["accounts"]["swile"]["balance_cents"] == 9413
    assert st["summary"] == "Sincronizado: 2 movimientos nuevos" and st["summary_kind"] == "ok"
    assert swile_sync.status_view()["state"] == "conectada"
    # El estado no lleva nada de los movimientos ni de la petición
    text = json.dumps(st)
    assert "Kiosco" not in text and "psu" not in text.lower() and "testclient" not in text


def test_cuenta_como_dueno_delante_y_nunca_pide_todo_el_historial(web, eb, sinc):  # noqa: F811
    from app import bank_sync, db
    conectar_bancos(eb)
    # Hay dinero recibido importado: el repaso de fechas está pendiente y «Sincronizar ahora» lo pediría.
    eb.transactions[B].append(tx("b2", "25.00", days_ago(3), debit=False, name="Empresa Inventada"))
    assert bank_sync.sync("boursobank")["ok"]
    with db.connect() as con:                                  # como una Hucha de antes de esa regla
        con.execute("DELETE FROM settings WHERE key LIKE 'eb_fechas_%'")
    assert bank_sync.dates_state("boursobank")["done"] is False
    eb.calls.clear()

    lanzar(web, sinc)
    calls = eb.of("balances") + eb.of("transactions")
    assert calls and all(c["headers"].get("psu-ip-address") == "testclient" for c in calls)
    assert all(c["headers"].get("psu-user-agent") for c in calls)
    assert [c["params"].get("strategy") for c in eb.of("transactions")] == ["default", "default"]
    assert bank_sync.dates_state("boursobank")["tries"] == 0 and bank_sync.dates_state("revolut")["tries"] == 0

    # Control: la misma llamada sin `redate=False` (el botón de Ajustes) sí lo habría pedido.
    eb.calls.clear()
    assert bank_sync.sync("boursobank", psu_headers={"Psu-Ip-Address": "203.0.113.7"})["ok"]
    assert "longest" in [c["params"].get("strategy") for c in eb.of("transactions")]


def test_antes_del_minimo_no_se_llama_a_nadie(web, eb, sinc, monkeypatch):  # noqa: F811
    from app import repo
    conectar_bancos(eb)
    assert lanzar(web, sinc)["started"] is True
    hechas = len(eb.calls)
    assert hechas > 0

    again = lanzar(web, sinc)
    assert again["started"] is False and again["reason"] == "reciente"
    assert again["message"] == "Actualizado hace un momento" and len(eb.calls) == hechas
    assert again["run"] == 1                                   # sigue siendo la tanda de antes

    # Pasado el mínimo (2 minutos de fábrica) vuelve a arrancar
    real = sinc._now
    monkeypatch.setattr(sinc, "_now", lambda: real() + timedelta(seconds=119))
    assert lanzar(web, sinc)["reason"] == "reciente"
    monkeypatch.setattr(sinc, "_now", lambda: real() + timedelta(seconds=121))
    assert lanzar(web, sinc)["started"] is True and len(eb.calls) > hechas

    # El mínimo es un ajuste; un valor roto vale lo de fábrica y 0 lo quita
    repo.set_setting(sinc.INTERVAL_KEY, "patata")
    assert sinc.interval_seconds() == 120 and lanzar(web, sinc)["reason"] == "reciente"
    repo.set_setting(sinc.INTERVAL_KEY, "-5")
    assert sinc.interval_seconds() == 120
    repo.set_setting(sinc.INTERVAL_KEY, "0")
    assert lanzar(web, sinc)["started"] is True


def test_el_minimo_sobrevive_a_un_reinicio(web, eb, sinc):  # noqa: F811
    conectar_bancos(eb)
    assert lanzar(web, sinc)["started"] is True
    sinc.reset()                                               # la memoria se pierde, el ajuste no
    hechas = len(eb.calls)
    assert lanzar(web, sinc)["reason"] == "reciente" and len(eb.calls) == hechas


def test_nunca_dos_tandas_a_la_vez(web, eb, sinc, monkeypatch):  # noqa: F811
    from app import bank_sync
    conectar_bancos(eb)
    dentro, soltar, llamadas = threading.Event(), threading.Event(), []
    real = bank_sync.sync

    def lenta(key, **kw):
        llamadas.append(key)
        dentro.set()
        assert soltar.wait(20)
        return real(key, **kw)

    monkeypatch.setattr(bank_sync, "sync", lenta)
    try:
        r1 = web.post("/sincronizar/todo", headers=APP).json()
        assert r1["started"] is True and dentro.wait(10)
        st = estado(web)
        assert st["running"] is True and st["summary"] == ""
        assert st["accounts"]["revolut"]["state"] == "syncing" and st["accounts"]["boursobank"]["state"] == "waiting"
        assert "balance_cents" not in st["accounts"]["revolut"]

        r2 = web.post("/sincronizar/todo", headers=APP).json()
        assert r2["started"] is False and r2["reason"] == "en_marcha" and r2["run"] == r1["run"] and r2["running"] is True
        # Inicio, pedido a media tanda, sale ya con las tarjetas ocupadas
        html = web.get("/").text
        assert "data-sync-on data-sync-running>" in html and 'data-sync-card="revolut" data-sync="syncing"' in html
        assert 'data-sync-card="boursobank" data-sync="waiting"' in html and 'aria-busy="true"' in html
    finally:
        soltar.set()
    assert sinc.wait()
    assert llamadas == ["revolut", "boursobank"]               # cada banco una sola vez
    assert estado(web)["running"] is False
    assert "data-sync-on>" in web.get("/").text


def test_el_fallo_de_una_fuente_no_para_a_las_demas(web, eb, sw, sinc):  # noqa: F811
    from app import swile_sync
    conectar_bancos(eb)
    swile_link()
    assert swile_sync.sync()["ok"]
    sw.refresh_valid.clear()                                   # Swile ya no acepta la sesión guardada
    sw.access_valid.clear()
    eb.fail["balances"] = [(500, "ASPSP_ERROR")]               # y el primer banco (Revolut) no contesta
    eb.transactions[B].append(tx("b9", "4.00", days_ago(0), name="Mercado Inventado"))

    lanzar(web, sinc)
    st = estado(web)
    acc = st["accounts"]
    assert acc["revolut"]["state"] == "failed" and acc["revolut"]["reason"] == sinc.R_SILENT_BANK
    assert acc["swile"]["state"] == "failed" and acc["swile"]["reason"] == "La sesión ha caducado. Conéctalo otra vez."
    assert acc["boursobank"]["state"] == "done" and acc["boursobank"]["new"] == 1
    assert st["summary"] == "1 movimiento nuevo. No se ha podido actualizar Revolut ni Swile." and st["summary_kind"] == "aviso"

    # Inicio enseña la marca con el motivo en las dos que han fallado, y nada en la que ha ido bien
    html = web.get("/").text
    assert 'data-sync-card="swile" data-sync="failed"' in html and "Conéctalo otra vez." in html
    assert 'data-sync-card="revolut" data-sync="failed"' in html
    assert 'data-sync-card="boursobank">' in html


def test_una_excepcion_inesperada_tampoco_para_a_las_demas(web, eb, sw, sinc, monkeypatch):  # noqa: F811
    from app import swile_sync
    conectar_bancos(eb)
    swile_link()

    def rota():
        raise RuntimeError("algo inesperado")

    monkeypatch.setattr(swile_sync, "sync", rota)
    lanzar(web, sinc)
    acc = estado(web)["accounts"]
    assert acc["swile"]["state"] == "failed" and acc["swile"]["reason"] == sinc.R_INTERNAL
    assert acc["revolut"]["state"] == "done" and acc["boursobank"]["state"] == "done"


# ───────────────────────── lo que no se llama ─────────────────────────

def test_sin_conexion_lo_dice_y_no_llama_a_nadie(eb, sw, monkeypatch):  # noqa: F811
    """Los tests corren con HUCHA_OFFLINE=1: aquí NO se cambia `offline`."""
    from app.main import app
    from app.routes import sincronizar
    sincronizar.reset()
    conectar_bancos(eb)
    swile_link()
    sw.calls.clear()                                           # conectar ya habló con Swile
    spawned = []
    monkeypatch.setattr(sincronizar, "_spawn", lambda run: spawned.append(run))
    with TestClient(app) as c:
        r = c.post("/sincronizar/todo", headers=APP).json()
        assert r["started"] is False and r["reason"] == "offline" and "sin conexión" in r["message"]
        assert c.get("/sincronizar/estado", headers=APP).json()["run"] == 0
    assert not spawned and not eb.calls and not sw.calls


def test_una_cuenta_a_mano_o_sin_conectar_no_hace_nada(web, eb, sinc):  # noqa: F811
    from app import bank_sync
    eb.set_balance(R, "40.00")
    link("revolut")
    assert bank_sync.sync("revolut", first=True)["ok"]
    lanzar(web, sinc)
    acc = estado(web)["accounts"]
    assert acc["revolut"]["state"] == "done"
    for key in ("swile", "boursobank"):
        assert acc[key] == {"state": "skipped", "connected": False, "reason": "", "new": 0,
                            "name": bank_sync.ACCOUNT_NAMES[key]}
    html = web.get("/").text
    assert 'data-sync-card="swile">' in html and 'data-sync-card="boursobank">' in html


def test_sin_nada_conectado_no_arranca(web, sinc):
    r = lanzar(web, sinc)
    assert r["started"] is False and r["reason"] == "nada" and r["run"] == 0


def test_con_datos_de_ejemplo_no_arranca(client, monkeypatch):
    from app.routes import sincronizar
    sincronizar.reset()
    monkeypatch.setattr(sincronizar, "offline", lambda: False)
    r = client.post("/sincronizar/todo", headers=APP).json()
    assert r["started"] is False and r["reason"] == "demo"
    html = client.get("/").text
    assert "data-sync-on" not in html and "data-sync-button" not in html and "data-ptr" not in html


def test_donde_hay_que_mirar_algo_no_se_insiste(web, eb, sw, sinc):  # noqa: F811
    from app import bank_sync, db, swile_sync
    conectar_bancos(eb)
    swile_link()
    assert swile_sync.sync()["ok"]
    sw.calls.clear()
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET status = 'error', last_error = 'x' WHERE account_key = 'revolut'")
        con.execute("UPDATE bank_connections SET valid_until = ? WHERE account_key = 'boursobank'",
                    ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))
    swile_sync._save_state(status="error", last_error="x")

    r = lanzar(web, sinc)
    assert r["started"] is True                                # hay cosas conectadas: se marcan, pero…
    assert not eb.calls and not sw.calls                       # …no se llama a ninguna
    acc = estado(web)["accounts"]
    assert acc["revolut"]["state"] == "failed" and acc["revolut"]["reason"] == sinc.R_ERROR
    assert acc["boursobank"]["state"] == "failed" and acc["boursobank"]["reason"] == sinc.R_EXPIRED_BANK
    assert acc["swile"]["state"] == "failed" and acc["swile"]["reason"] == sinc.R_ERROR
    assert bank_sync.connection("revolut")["status"] == "error"


def test_si_pidieron_esperar_por_exceso_de_consultas_se_espera(web, eb, sinc):  # noqa: F811
    from app import bank_sync
    conectar_bancos(eb)
    eb.fail["balances"] = [(429, "ASPSP_RATE_LIMIT_EXCEEDED")]
    assert bank_sync.sync("revolut")["ok"] is False             # el banco pide esperar (6 horas)
    eb.calls.clear()
    lanzar(web, sinc)
    acc = estado(web)["accounts"]
    assert acc["revolut"]["state"] == "failed" and acc["revolut"]["reason"] == sinc.R_WAIT_BANK
    assert acc["boursobank"]["state"] == "done"
    assert all("uid-revolut" not in c["path"] for c in eb.calls)


def test_sin_las_cabeceras_del_dueno_solo_se_consulta_si_ya_tocaba(web, eb, sinc):  # noqa: F811
    """Si el banco exige una cabecera que Hucha no puede dar, la consulta contaría como hecha sin
    el dueño delante (el banco deja pocas al día): se guarda la regla del planificador, 6 horas."""
    from app import bank_sync, db
    eb.set_balance(R, "40.00")
    bank_sync.store_session("revolut", "Banco", "FR", session_response("sesion-revolut", [REVOLUT]),
                            ["Psu-Geo-Location"])
    rows = bank_sync.bank_accounts("revolut")
    bank_sync.save_mapping("revolut", {a["id"]: "revolut" for a in rows})
    assert bank_sync.sync("revolut", first=True)["ok"]
    eb.calls.clear()

    lanzar(web, sinc)
    acc = estado(web)["accounts"]["revolut"]
    assert acc["state"] == "skipped" and acc["connected"] is True and not eb.calls

    sinc.reset()
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET last_sync = ? WHERE account_key = 'revolut'",
                    ((datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(),))
        con.execute("DELETE FROM settings WHERE key = ?", (sinc.LAST_KEY,))
    lanzar(web, sinc)
    assert estado(web)["accounts"]["revolut"]["state"] == "done"
    assert eb.calls and all("psu-ip-address" not in c["headers"] for c in eb.calls)


# ───────────────────────── la ruta y el HTML ─────────────────────────

def test_sin_javascript_la_ruta_redirige_a_inicio_con_un_aviso(web, eb, sinc):  # noqa: F811
    conectar_bancos(eb)
    r = web.post("/sincronizar/todo", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?toast=")
    assert sinc.wait()
    assert estado(web)["accounts"]["revolut"]["state"] == "done"


def test_hace_falta_sesion(eb, sinc):  # noqa: F811
    from app.main import app
    with TestClient(app) as c:
        anonymous(c)
        r = c.post("/sincronizar/todo", headers=APP)
        assert r.status_code == 401 and r.headers.get("X-Hucha-Login") == "1"
        assert c.get("/sincronizar/estado", headers=APP).status_code == 401
        assert c.get("/sincronizar/estado", follow_redirects=False).status_code == 303


def test_el_estado_sin_ninguna_tanda(web):
    assert estado(web) == {"run": 0, "running": False, "accounts": {}, "summary": "", "summary_kind": "ok"}


def test_ganchos_del_html_en_inicio(web, eb, sinc):  # noqa: F811
    conectar_bancos(eb)
    html = web.get("/").text
    assert "data-sync-root" in html and "data-sync-on" in html
    assert '<form method="post" action="/sincronizar/todo"' in html and "data-sync-form" in html
    assert 'type="submit"' in html and "data-sync-button" in html and "<span>Actualizar</span>" in html
    assert "data-ptr" in html and 'role="status" data-sync-text' in html and "Actualizado hoy," in html
    for key in ("revolut", "swile", "boursobank"):
        assert f'data-sync-card="{key}"' in html
    assert html.count("data-sync-why") >= 3 and html.count('data-sync-why data-name') == 3
    assert "no se ha actualizado. Ver por qué." in html
    # Nada marcado mientras no haya una tanda, y la onda y el gesto están en la hoja de estilos de la pantalla
    assert 'data-sync="' not in html.split("</style>", 1)[1].split("<script>", 1)[0]
    for css in ("inicio-barrido", "prefers-reduced-motion: reduce", "inicio-destello", "overscroll-behavior-y: none",
                ".inicio-tile[data-sweep]::after"):
        assert css in html
    assert "/sincronizar/estado" in html and "touchmove" in html and "Hucha.onLeave" in html
    # La tarjeta sigue siendo el enlace a sus movimientos y el botón del motivo va fuera de él
    assert '<a href="/movimientos?cuenta=revolut" class="inicio-tile"' in html
    tarjeta = html.split('data-sync-card="revolut"', 1)[1].split("</li>", 1)[0]
    assert tarjeta.index("</a>") < tarjeta.index("data-sync-why")
    # «Próximos pagos» y lo demás de Inicio no llevan nada de esto
    assert "data-sync" not in html.split('id="inicio-mov-titulo"', 1)[1].split("<script>", 1)[0]


def test_las_marcas_de_una_tanda_no_se_quedan_para_siempre(web, eb, sw, sinc, monkeypatch):  # noqa: F811
    from app import swile_sync
    conectar_bancos(eb)
    swile_link()
    monkeypatch.setattr(swile_sync, "sync", lambda: {"ok": False, "error_code": "SHAPE"})
    lanzar(web, sinc)
    assert 'data-sync-card="swile" data-sync="failed"' in web.get("/").text
    real = sinc._now
    monkeypatch.setattr(sinc, "_now", lambda: real() + timedelta(minutes=31))
    assert 'data-sync-card="swile">' in web.get("/").text


def test_la_entrada_del_banco_sigue_teniendo_la_forma_que_se_usa_aqui():
    import inspect
    from app import bank_sync, swile_sync
    from app.routes import banco
    assert {"psu_headers", "redate"} <= set(inspect.signature(bank_sync.sync).parameters)
    assert list(inspect.signature(banco._psu_headers).parameters) == ["request", "conn"]
    assert all(p.default is not inspect.Parameter.empty for p in inspect.signature(swile_sync.sync).parameters.values())


# ───────────────────────── lo que encontró la revisión ─────────────────────────

def test_el_minimo_vale_aunque_no_se_pueda_apuntar_la_hora(web, eb, sinc, monkeypatch):  # noqa: F811
    from app import repo
    conectar_bancos(eb)
    real = repo.set_setting

    def sin_escribir(key, value):
        if key == sinc.LAST_KEY:
            raise RuntimeError("base de datos ocupada (inventado)")
        return real(key, value)
    monkeypatch.setattr(sinc.repo, "set_setting", sin_escribir)
    assert lanzar(web, sinc)["started"] is True
    assert repo.get_setting(sinc.LAST_KEY, "") == ""           # no se pudo apuntar…
    hechas = len(eb.calls)
    again = lanzar(web, sinc)                                  # …pero el mínimo se mide con la memoria
    assert again["started"] is False and again["reason"] == "reciente" and len(eb.calls) == hechas


def test_la_tanda_sigue_en_marcha_mientras_se_apunta_la_hora(web, eb, sinc, monkeypatch):  # noqa: F811
    from app import repo
    conectar_bancos(eb)
    real, visto = repo.set_setting, {}

    def mirando(key, value):
        if key == sinc.LAST_KEY:
            visto["running"] = sinc.status()["running"]
            visto["otra"] = sinc.start()["reason"]             # quien llegue en ese hueco no arranca nada
        return real(key, value)
    monkeypatch.setattr(sinc.repo, "set_setting", mirando)
    assert lanzar(web, sinc)["started"] is True
    assert visto == {"running": True, "otra": "en_marcha"}
    assert estado(web)["running"] is False and estado(web)["run"] == 1


def test_sin_cabeceras_del_dueno_un_fallo_deja_al_banco_en_espera(web, eb, sinc):  # noqa: F811
    """Sin poder dar las cabeceras del dueño cada consulta cuenta como desatendida: tras un fallo
    el banco queda en espera (como con el planificador) y los gestos siguientes no lo llaman."""
    from app import bank_sync, db
    eb.set_balance(R, "40.00")
    bank_sync.store_session("revolut", "Banco", "FR", session_response("sesion-revolut", [REVOLUT]),
                            ["Psu-Geo-Location"])
    rows = bank_sync.bank_accounts("revolut")
    bank_sync.save_mapping("revolut", {a["id"]: "revolut" for a in rows})
    assert bank_sync.sync("revolut", first=True)["ok"]
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET last_sync = ? WHERE account_key = 'revolut'",
                    ((datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(),))
        con.execute("DELETE FROM settings WHERE key = ?", (sinc.LAST_KEY,))
    sinc.reset()
    eb.calls.clear()
    eb.fail["balances"] = [(503, "ASPSP_ERROR")]
    lanzar(web, sinc)
    assert estado(web)["accounts"]["revolut"]["state"] == "failed" and eb.calls
    assert bank_sync.connection("revolut")["next_sync_after"]
    for _ in range(3):                                         # tres gestos más, pasado el mínimo
        with db.connect() as con:
            con.execute("DELETE FROM settings WHERE key = ?", (sinc.LAST_KEY,))
        sinc.reset()
        eb.calls.clear()
        lanzar(web, sinc)
        acc = estado(web)["accounts"]["revolut"]
        assert acc["state"] == "skipped" and not eb.calls


def test_la_onda_pasa_una_vez_por_todas_las_tarjetas_al_acabar(web, eb, sinc):  # noqa: F811
    conectar_bancos(eb)
    script = web.get("/").text.split("data-sync-root", 1)[1]
    script = script[script.index("function paint("):]
    paint = script[:script.index("function waveAll(")]
    assert "sweep(" not in paint and "fresh[key] = true" in paint          # tarjeta a tarjeta solo el saldo
    wave = script[script.index("function waveAll("):script.index("function finish(")]
    assert "sweep(cards[key], n++)" in wave and "seen[key] === 'done'" in wave
    finish = script[script.index("function finish("):]
    assert finish.index("waveAll()") < finish.index("Hucha.refresh")
