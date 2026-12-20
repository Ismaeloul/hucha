"""Navegación: barra inferior (Inicio · Ahorro · Chat · Mensuales · Resumen), sin botón flotante,
y Movimientos como pantalla que se abre desde Inicio (una cuenta o todas) y vuelve a Inicio."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import assistant, repo
from app.web import NAV_TABS


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _nav(html: str) -> list[tuple[str, str, str]]:
    """[(href, id de pestaña, etiqueta)] de la barra inferior, en orden."""
    bar = html[html.index('<nav class="app-nav"'):]
    bar = bar[:bar.index("</nav>")]
    return re.findall(r'<a href="([^"]+)" data-tab="([^"]+)"[^>]*>.*?app-nav-label">([^<]+)<', bar, re.S)


def _marked(html: str) -> list[str]:
    return re.findall(r'data-tab="([^"]+)" aria-current="page"', html)


def _view(html: str) -> str:
    return html[html.index('id="view"'):]


# ───────────────────────── barra inferior ─────────────────────────

def test_cinco_pestanas_en_orden_y_sin_movimientos(client):
    tabs = _nav(client.get("/").text)
    assert tabs == [("/", "inicio", "Inicio"), ("/ahorro", "ahorro", "Ahorro"), ("/asistente", "asistente", "Chat"),
                    ("/suscripciones", "suscripciones", "Mensuales"), ("/resumen", "resumen", "Resumen")]
    assert [t[0] for t in NAV_TABS][2] == "asistente"           # el chat, en el centro
    assert all("movimientos" not in href for href, _id, _label in tabs)


@pytest.mark.parametrize("path, tab", [("/", "inicio"), ("/ahorro", "ahorro"), ("/asistente", "asistente"),
                                        ("/suscripciones", "suscripciones"), ("/resumen", "resumen")])
def test_cada_pestana_se_marca_a_si_misma(client, path, tab):
    assert _marked(client.get(path).text) == [tab]


@pytest.mark.parametrize("path", ["/", "/movimientos", "/movimientos?cuenta=revolut", "/ahorro", "/asistente",
                                  "/suscripciones", "/resumen", "/categorias", "/ajustes"])
def test_no_queda_boton_flotante(client, path):
    html = client.get(path).text
    assert "app-fab" not in html
    assert html.count('href="/asistente"') == html.count('href="/asistente" data-tab="asistente"') + \
        html.count('<a href="/asistente" class="btn')      # solo la pestaña (y el botón de Resumen)


def test_ni_en_el_css_ni_en_el_js_queda_el_boton_flotante(client):
    for path in ("/static/app.css", "/static/app.js"):
        assert "fab" not in client.get(path).text.lower(), path


def test_la_pestana_del_centro_tiene_su_estilo_y_la_barra_se_esconde_con_el_teclado(client):
    css = client.get("/static/app.css").text
    assert '.app-nav a[data-tab="asistente"] .app-nav-pill' in css
    assert "html.kb-open .app-nav { display: none; }" in css
    assert "kb-open" in client.get("/static/app.js").text


# ───────────────────────── el chat es una pestaña ─────────────────────────

def test_el_chat_es_raiz_de_pestana_con_la_barra(client):
    html = client.get("/asistente").text
    view = _view(html)
    assert 'data-tab="asistente"' in view[:400] and 'data-depth="0"' in view[:400] and 'data-chrome="full"' in view[:400]
    assert '<body class="bg-surface text-on-surface font-body antialiased" data-chrome="full">' in html
    assert "data-back" not in view                       # ya no es una pantalla a la que se entra
    assert "asistente-composer" in view and "var(--nav-h)" in view      # el campo, encima de la barra
    assert "html.kb-open .asistente-composer { bottom: var(--kb); }" in view


# ───────────────────────── Movimientos se abre desde Inicio ─────────────────────────

def test_inicio_enlaza_cada_cuenta_y_ver_todos(client):
    html = client.get("/").text
    for key in ("revolut", "swile", "boursobank"):
        tile = re.search(r'<a href="/movimientos\?cuenta=%s" class="inicio-tile" data-press>(.*?)</a>' % key, html, re.S)
        assert tile, key
        assert "chevron_right" in tile.group(1) and "ver sus movimientos" in tile.group(1)
        assert "inicio-tile-saldo" in tile.group(1) and "inicio-tile-valor" in tile.group(1)    # sus cifras siguen
    assert re.search(r'<a href="/ahorro" class="inicio-hero"', html)          # el ahorro, a su pantalla de siempre
    assert 'href="/movimientos" class="text-link' in html                      # «Ver todos»


@pytest.mark.parametrize("cuenta, titulo, add", [
    ("revolut", "Revolut", "/movimientos/nuevo?cuenta=revolut&amp;volver=revolut"),
    ("swile", "Swile", "/movimientos/nuevo?cuenta=swile&amp;volver=swile"),
    ("boursobank", "Boursobank", "/movimientos/nuevo?cuenta=boursobank&amp;volver=boursobank"),
    ("lep", "LEP", "/movimientos/nuevo?cuenta=lep&amp;volver=lep"),
    ("ahorro", "Ahorro", "/movimientos/nuevo?volver=ahorro"),
    ("", "Movimientos", "/movimientos/nuevo"),
])
def test_pantalla_de_una_cuenta(client, cuenta, titulo, add):
    html = client.get("/movimientos" + (f"?cuenta={cuenta}" if cuenta else "")).text
    view = _view(html)
    assert _marked(html) == []                                       # ninguna pestaña marcada
    assert 'data-tab=""' in view[:300] and 'data-depth="1"' in view[:300] and 'data-chrome="full"' in view[:300]
    assert f"<title>{titulo} — Hucha</title>" in html
    header = view[:view.index("</header>")]
    assert re.search(r'<a href="/" data-back aria-label="Volver"', header)          # flecha: enlace de verdad a Inicio
    assert re.search(r"<h1[^>]*>%s</h1>" % titulo, header)
    assert f'<a href="{add}" data-sheet aria-label="Añadir movimiento' in header
    assert 'aria-label="Ajustes"' not in header
    # sin selector de cuenta dentro
    assert "Filtrar por cuenta" not in view and "Filtrar por libreta" not in view and 'class="chips' not in view
    # buscar y filtrar conservan la cuenta
    form = view[view.index('<form method="get" action="/movimientos"'):]
    form = form[:form.index("</form>")]
    assert ('<input type="hidden" name="cuenta" value="%s">' % cuenta in form) == bool(cuenta)
    assert 'name="q"' in form and 'name="categoria"' in form and 'name="tipo"' in form


def test_todas_las_cuentas_dice_la_cuenta_en_cada_fila(client):
    view = _view(client.get("/movimientos").text)
    assert " · Revolut</" in view or "· Revolut" in view
    assert "· Swile" in view and "· Boursobank" in view


def test_filtros_quitar_filtros_y_ver_mas_conservan_la_cuenta(empty_client):
    for i in range(95):
        repo.add_transaction("revolut", 100 + i, f"Tienda {i}", category="comida")
    repo.add_transaction("swile", 500, "Otra cuenta", category="comida")
    view = _view(empty_client.get("/movimientos?cuenta=revolut&categoria=comida&tipo=gasto").text)
    links = [h.replace("&amp;", "&") for h in re.findall(r'href="(/movimientos\?[^"]*)"', view)]
    assert links and all(parse_qs(urlsplit(h).query).get("cuenta") == ["revolut"] for h in links), links
    more = [h for h in links if "n=" in h]
    assert more and parse_qs(urlsplit(more[0]).query) == {"cuenta": ["revolut"], "categoria": ["comida"],
                                                          "tipo": ["gasto"], "n": ["80"]}
    assert "Otra cuenta" not in view
    second = _view(empty_client.get(more[0]).text)
    assert second.count('data-sheet="/movimientos/') == 80 and "Otra cuenta" not in second
    assert "n=120" in second
    # sin resultados: el botón no saca de la cuenta
    nada = _view(empty_client.get("/movimientos?cuenta=revolut&q=zzzzqq").text)
    assert "Nada con estos filtros" in nada and "Ver todo lo de Revolut" in nada
    assert 'href="/movimientos?cuenta=revolut" data-nav="replace" class="btn' in nada


def test_las_filas_abren_el_detalle_con_la_cuenta_de_vuelta(empty_client):
    tx = repo.add_transaction("revolut", 1234, "Panadería inventada", category="comida")
    view = _view(empty_client.get("/movimientos?cuenta=revolut").text)
    assert f'data-sheet="/movimientos/{tx}?volver=revolut"' in view
    assert f'data-sheet="/movimientos/{tx}"' in _view(empty_client.get("/movimientos").text)
    detalle = _view(empty_client.get(f"/movimientos/{tx}?volver=revolut").text)
    assert '<a href="/movimientos?cuenta=revolut" data-back' in detalle
    for action in (f"/movimientos/{tx}?volver=revolut", f"/movimientos/{tx}/categoria?volver=revolut",
                   f"/movimientos/{tx}/eliminar?volver=revolut"):
        assert f'action="{action}"' in detalle, action
    suelto = _view(empty_client.get(f"/movimientos/{tx}").text)
    assert '<a href="/movimientos" data-back' in suelto and f'action="/movimientos/{tx}/eliminar"' in suelto
    # un valor raro no se cuela en la URL
    raro = _view(empty_client.get(f"/movimientos/{tx}?volver=//otro.sitio").text)
    assert "otro.sitio" not in raro and '<a href="/movimientos" data-back' in raro


def _loc(r) -> str:
    assert r.status_code == 303, r.text[:200]
    return urlsplit(r.headers["location"]).path + "?" + "&".join(
        f"{k}={v[0]}" for k, v in parse_qs(urlsplit(r.headers["location"]).query).items() if k not in ("toast", "toast_kind", "toast_sig"))


def test_anadir_editar_recategorizar_y_eliminar_vuelven_a_la_misma_cuenta(empty_client):
    c = empty_client
    form = _view(c.get("/movimientos/nuevo?cuenta=swile&volver=swile").text)
    assert '<input type="hidden" name="volver" value="swile">' in form
    assert '<a href="/movimientos?cuenta=swile" data-back' in form
    assert 'name="volver"' not in _view(c.get("/movimientos/nuevo?cuenta=swile").text)
    nuevo = {"tipo": "gasto", "amount": "7,50", "description": "Bocadillo inventado", "account": "swile",
             "category": "comida", "date": "2026-12-01"}
    assert _loc(c.post("/movimientos/nuevo", data={**nuevo, "volver": "swile"}, follow_redirects=False)) == "/movimientos?cuenta=swile"
    assert _loc(c.post("/movimientos/nuevo", data=nuevo, follow_redirects=False)) == "/movimientos?"
    assert _loc(c.post("/movimientos/nuevo", data={**nuevo, "volver": "https://otro.sitio"}, follow_redirects=False)) == "/movimientos?"
    # un 422 conserva la vuelta
    mal = c.post("/movimientos/nuevo", data={**nuevo, "amount": "", "volver": "swile"})
    assert mal.status_code == 422 and '<input type="hidden" name="volver" value="swile">' in mal.text
    tx = repo.transactions(account="swile")[0]["id"]
    editar = {"tipo": "gasto", "amount": "8,00", "description": "Bocadillo inventado", "account": "swile",
              "category": "comida", "date": "2026-12-01"}
    assert _loc(c.post(f"/movimientos/{tx}?volver=swile", data=editar, follow_redirects=False)) == "/movimientos?cuenta=swile"
    assert _loc(c.post(f"/movimientos/{tx}", data=editar, follow_redirects=False)) == "/movimientos?"
    assert _loc(c.post(f"/movimientos/{tx}/categoria?volver=swile", data={"category": "ocio"}, follow_redirects=False)) == "/movimientos?cuenta=swile"
    mal = c.post(f"/movimientos/{tx}?volver=swile", data={**editar, "amount": "x"})
    assert mal.status_code == 422 and f'action="/movimientos/{tx}/eliminar?volver=swile"' in mal.text
    assert _loc(c.post(f"/movimientos/{tx}/eliminar?volver=swile", follow_redirects=False)) == "/movimientos?cuenta=swile"
    assert _loc(c.post(f"/movimientos/{tx}/eliminar?volver=swile", follow_redirects=False)) == "/movimientos?cuenta=swile"   # ya no existe
    assert repo.transaction(tx) is None


# ───────────────────────── nada apunta a una pestaña que ya no existe ─────────────────────────

def test_los_enlaces_del_asistente_siguen_llevando_a_pantallas_que_existen(client):
    from tests.conftest import app_routes
    from app.main import app
    gets = {path for path, methods in app_routes(app) if "GET" in methods}
    for path in sorted(assistant.LINK_PATHS):
        assert path in gets, path
        r = client.get(path)
        assert r.status_code == 200 and 'id="view"' in r.text, path
    html = assistant.to_html("Mira [[enlace:/movimientos|Ver movimientos]]")
    assert 'href="/movimientos"' in str(html)


def test_ninguna_plantilla_marca_la_pestana_movimientos():
    from pathlib import Path
    for f in Path("app/templates").glob("*.html"):
        text = f.read_text(encoding="utf-8")
        assert 'set tab = "movimientos"' not in text, f.name
