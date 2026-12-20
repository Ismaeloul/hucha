"""Tema claro / oscuro / automático: el ajuste, cómo sale en <html>, que no quede ningún
color escrito a mano fuera de app/static/theme.css y que los dos temas se lean bien."""
import json
import re
import sys
from pathlib import Path

import pytest

from app import repo, theme, web
from tests.conftest import app_routes

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_contrast  # noqa: E402

TEMPLATES = sorted((ROOT / "app" / "templates").glob("*.html"))
APP_CSS = ROOT / "app" / "static" / "app.css"
APP_JS = ROOT / "app" / "static" / "app.js"
THEME_CSS = ROOT / "app" / "static" / "theme.css"
TAILWIND_CSS = ROOT / "app" / "static" / "tailwind.css"
TAILWIND_CONFIG = ROOT / "tailwind.config.js"

# Los colores del tema oscuro son los que la app tuvo siempre: no deben moverse.
OSCURO_DE_SIEMPRE = {
    "primary": "#5AF0B3", "on-primary": "#003825", "primary-container": "#34D399",
    "on-primary-container": "#003825", "secondary": "#9DD2B6", "on-secondary": "#003825",
    "secondary-container": "#1C503A", "on-secondary-container": "#B8EFD1",
    "warning": "#FBBF24", "on-warning": "#2B1B00", "warning-container": "#452B00",
    "on-warning-container": "#FDE68A", "error": "#FFB4AB", "on-error": "#690005",
    "error-container": "#93000A", "on-error-container": "#FFDAD6",
    "background": "#0E1511", "on-background": "#DDE4DD", "surface": "#0E1511",
    "surface-dim": "#09100C", "surface-bright": "#333B36",
    "surface-container-lowest": "#09100C", "surface-container-low": "#161D19",
    "surface-container": "#1A211D", "surface-container-high": "#242C27",
    "surface-container-highest": "#2F3632", "on-surface": "#DDE4DD",
    "on-surface-variant": "#BBCAC0", "outline": "#85948B", "outline-variant": "#2F3632",
    # lo que antes iba escrito a mano en app.css y en las plantillas
    "inverse-surface": "#E3EAE3", "inverse-on-surface": "#101713", "inverse-primary": "#0B7A52",
    "on-toast-error": "#410002", "toast-error-icon": "#BA1A1A", "toast-error": "#FFDAD6",
    "toast-warning": "#FDE68A", "on-toast-warning": "#2B1B00", "toast-warning-icon": "#8A5A00",
    "hero-1": "#183628", "hero-2": "#15201B", "hero-3": "#111814", "primary-dim": "#2F5A47",
    "on-surface-strong": "#FFFFFF", "shadow": "#000000", "scrim": "#030705", "sheen": "#FFFFFF",
    # categorías (los de la columna categories.color)
    "cat-comida": "#5AF0B3", "cat-suscripciones": "#9DD2B6", "cat-transporte": "#7DD3FC",
    "cat-ocio": "#C4B5FD", "cat-hogar": "#FDE68A", "cat-ropa": "#F9A8D4", "cat-salud": "#FCA5A5",
    "cat-familia": "#FDBA74", "cat-otros": "#85948B",
}


def _html_tag(html: str) -> str:
    return re.search(r"<html\b[^>]*>", html).group(0)


def _meta(html: str, name: str) -> str:
    return re.search(rf'<meta name="{name}" content="([^"]*)"', html).group(1)


# ───────────────────────── el ajuste ─────────────────────────

def test_default_theme_is_light(client):
    assert repo.get_setting("theme") == "claro" and theme.current() == "claro"
    html = client.get("/").text
    assert 'data-tema="claro"' in _html_tag(html) and 'data-tema-pref="claro"' in _html_tag(html)
    assert _meta(html, "theme-color") == theme.hex_color("claro", "surface") == "#F2F6F3"
    assert _meta(html, "color-scheme") == "light"
    assert 'name="apple-mobile-web-app-status-bar-style" content="default"' in html


@pytest.mark.parametrize("value, tema, scheme", [("oscuro", "oscuro", "dark"), ("claro", "claro", "light"),
                                                ("auto", "claro", "light")])
def test_theme_is_saved_and_painted_on_html(client, value, tema, scheme):
    r = client.post("/ajustes/apariencia", data={"theme": value}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/ajustes?toast=")
    assert repo.get_setting("theme") == value
    for path in ("/", "/ajustes", "/movimientos", "/asistente", "/banco", "/ajustes/saldos"):
        html = client.get(path).text
        tag = _html_tag(html)
        assert f'data-tema="{tema}"' in tag and f'data-tema-pref="{value}"' in tag, path
        assert _meta(html, "color-scheme") == scheme
        assert _meta(html, "theme-color") == theme.hex_color(tema, "surface")
    # los dos colores van siempre en la etiqueta: el script los usa al cambiar de tema sin recargar
    assert 'data-claro="#F2F6F3"' in html and 'data-oscuro="#0E1511"' in html
    # la opción elegida sale marcada en Ajustes
    ajustes = client.get("/ajustes").text
    assert re.search(rf'<input type="radio" name="theme" value="{value}"[^>]*\bchecked\b', ajustes)
    assert len(re.findall(r'<input type="radio" name="theme"[^>]*\bchecked\b', ajustes)) == 1


def test_dark_theme_meta_and_status_bar(client):
    client.post("/ajustes/apariencia", data={"theme": "oscuro"})
    html = client.get("/").text
    assert _meta(html, "theme-color") == "#0E1511"
    assert 'name="apple-mobile-web-app-status-bar-style" content="black-translucent"' in html


@pytest.mark.parametrize("bad", ["", "rosa", "OSCURO2", "dark", "<script>", "claro oscuro", "a" * 5000])
def test_invalid_theme_is_422_and_changes_nothing(client, bad):
    client.post("/ajustes/apariencia", data={"theme": "oscuro"})
    r = client.post("/ajustes/apariencia", data={"theme": bad})
    assert r.status_code == 422
    assert 'id="view"' in r.text and 'role="alert"' in r.text and "Elige claro, oscuro o automático." in r.text
    assert repo.get_setting("theme") == "oscuro"
    assert client.post("/ajustes/apariencia").status_code == 422          # sin el campo


def test_theme_value_is_trimmed_and_case_insensitive(client):
    assert client.post("/ajustes/apariencia", data={"theme": " Oscuro "}, follow_redirects=False).status_code == 303
    assert repo.get_setting("theme") == "oscuro"


def test_unknown_stored_value_falls_back_to_light(client):
    repo.set_setting("theme", "fucsia")
    assert theme.current() == "claro"
    assert 'data-tema="claro"' in _html_tag(client.get("/").text)


def test_theme_needs_a_session_to_change(anon_client):
    r = anon_client.post("/ajustes/apariencia", data={"theme": "oscuro"}, follow_redirects=False)
    assert r.status_code == 401 and repo.get_setting("theme") == "claro"


def test_login_page_follows_the_theme(client, anon_client):
    html = anon_client.get("/entrar").text
    assert 'data-tema="claro"' in _html_tag(html) and _meta(html, "color-scheme") == "light"
    client.post("/ajustes/apariencia", data={"theme": "oscuro"})
    html = anon_client.get("/entrar").text
    assert 'data-tema="oscuro"' in _html_tag(html) and _meta(html, "theme-color") == "#0E1511"
    client.post("/ajustes/apariencia", data={"theme": "auto"})
    assert 'data-tema-pref="auto"' in _html_tag(anon_client.get("/entrar").text)


def test_head_script_resolves_auto_before_styles(client):
    """El script que elige el tema con «auto» va en el <head>, antes de las hojas de estilo."""
    html = client.get("/").text
    head = html[:html.index("</head>")]
    assert head.index("H.theme = function") < head.index("/static/theme.css") < head.index("/static/app.css")
    assert "prefers-color-scheme: dark" in head
    # y la política de contenido deja ejecutar ese script en línea
    assert "script-src 'self' 'unsafe-inline'" in client.get("/").headers["content-security-policy"]
    # el armazón aplica el tema de la página que llega (el <html> no se cambia al navegar)
    assert "data-tema-pref" in APP_JS.read_text(encoding="utf-8")


def test_apariencia_section_is_in_ajustes(client):
    html = client.get("/ajustes").text
    assert 'id="aj-apariencia"' in html and 'action="/ajustes/apariencia"' in html
    for label in ("Claro", "Oscuro", "Automático"):
        assert f"<span>{label}</span>" in html


# ───────────────────────── las paletas ─────────────────────────

def test_dark_palette_is_the_one_the_app_always_had():
    dark = theme.palette("oscuro")
    for name, expected in OSCURO_DE_SIEMPRE.items():
        assert theme.hex_color("oscuro", name) == expected, name
    assert set(dark) == set(OSCURO_DE_SIEMPRE)            # un color nuevo se apunta también aquí
    assert theme.alphas("oscuro") == {"shadow": 0.5, "scrim": 0.66, "glow": 1.0}


def test_both_palettes_have_the_same_names():
    assert check_contrast.same_tokens() == []
    assert set(theme.alphas("claro")) == set(theme.alphas("oscuro"))
    assert theme.palette("claro") != theme.palette("oscuro")


@pytest.mark.parametrize("name", ["claro", "oscuro"])
def test_contrast_is_aa_in_both_themes(name):
    assert check_contrast.problems(name) == []
    assert len(check_contrast.results(name)) > 60


def test_contrast_check_catches_a_bad_pair(monkeypatch):
    bad = dict(theme.palette("claro"), **{"on-surface-variant": (200, 205, 202)})
    monkeypatch.setattr(theme, "palette", lambda name: bad)
    assert any("on-surface-variant" in line for line in check_contrast.problems("claro"))
    assert round(check_contrast.ratio((0, 0, 0), (255, 255, 255)), 1) == 21.0


def test_category_colors_are_distinct_in_both_themes(empty_db):
    for name in ("claro", "oscuro"):
        colors = theme.palette(name)
        cats = [colors["cat-" + key] for key in theme.CATEGORY_KEYS]
        assert len(set(cats)) == len(cats), name
    assert theme.category_color("comida") == "rgb(var(--rgb-cat-comida))"
    assert theme.category_color("no-existe") == theme.category_color(None) == "rgb(var(--rgb-cat-otros))"
    assert theme.category_color('x"><script>') == "rgb(var(--rgb-cat-otros))"
    assert set(theme.CATEGORY_KEYS) == {c["key"] for c in repo.categories()}


def test_tailwind_reads_the_variables():
    config = TAILWIND_CONFIG.read_text(encoding="utf-8")
    tokens = set(re.findall(r"'([a-z-]+)'", config[config.index("const TOKENS"):config.index("];")]))
    assert tokens and tokens <= set(theme.palette("claro"))
    css = TAILWIND_CSS.read_text(encoding="utf-8")
    assert "rgb(var(--rgb-primary)" in css and "rgb(var(--rgb-surface-container)" in css
    assert "90 240 179" not in css and "#5af0b3" not in css.lower()       # ni rastro del color fijo


# ───────────────────────── ningún color escrito a mano ─────────────────────────

_HEX = re.compile(r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})\b")
_FUNC = re.compile(r"\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(\s*[\d.]", re.I)
_NAMED = re.compile(r"(?:^|[;{\s\"'])(?:color|background(?:-color)?|fill|stroke|border(?:-[a-z]+)*|outline(?:-color)?|"
                    r"box-shadow|text-shadow|stop-color|caret-color)\s*[:=]\s*[\"']?[^;{}\"']*?\b"
                    r"(white|black|red|green|blue|gray|grey|silver|orange|yellow|purple|pink)\b", re.I)
_TW_PALETTE = re.compile(r"(?<![\w-])(?:[a-z-]+:)*(?:text|bg|border|ring|fill|stroke|from|to|via|divide|outline|shadow|"
                         r"decoration|accent|caret|placeholder)-(?:white|black|slate|gray|zinc|neutral|stone|red|orange|"
                         r"amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)"
                         r"(?:-\d+)?(?:/\d+)?(?![\w-])")
_TW_ARBITRARY = re.compile(r"-\[(?:#|rgb|hsl)[^\]]*\]")


def color_literals(text: str, *, quoted_hex_only: bool = False) -> list[str]:
    """Colores escritos a mano en un texto (plantilla, CSS, JS o Python)."""
    text = re.sub(r"&#\d+;|&#x[0-9a-fA-F]+;", "", text)                     # entidades HTML
    found = []
    if quoted_hex_only:                                                    # en Python, # abre un comentario
        found += re.findall(r"""["']#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})["']""", text)
    else:
        for m in _HEX.finditer(text):
            before = text[max(0, m.start() - 12):m.start()]
            if re.search(r"""(?:href=["']|url\(|querySelector(?:All)?\(["']|getElementById\(["'])$""", before):
                continue                                                   # un ancla o un id, no un color
            found.append(m.group(0))
    found += [m.group(0) for m in _FUNC.finditer(text)]
    found += [m.group(1) for m in _NAMED.finditer(text)]
    found += [m.group(0) for m in _TW_PALETTE.finditer(text)]
    found += [m.group(0) for m in _TW_ARBITRARY.finditer(text)]
    return found


def test_color_scanner_finds_what_it_should():
    sample = """<a href="#view">x</a> <p style="color: #5AF0B3; background: rgba(0, 0, 0, .5)">
      <span class="text-white bg-red-500/20 hover:bg-black border-[#fff]"></span>
      <i style="fill: white"></i> <b style="color: var(--c-primary); background: rgb(var(--rgb-primary) / .2)"></b>
      <stop stop-color="#abc"/> hsl(120 50% 50%)"""
    assert color_literals(sample) == ["#5AF0B3", "#fff", "#abc", "rgba(0", "hsl(1", "white",
                                      "text-white", "bg-red-500/20", "hover:bg-black", "-[#fff]"]
    assert color_literals('x = "#85948B"  # 123 no es un color', quoted_hex_only=True) == ['"#85948B"']
    assert color_literals("text-on-surface bg-primary/20 border-outline-variant text-warning") == []


@pytest.mark.parametrize("path", TEMPLATES + [APP_CSS, APP_JS, TAILWIND_CONFIG], ids=lambda p: p.name)
def test_no_color_literals_in_templates_css_and_js(path):
    found = color_literals(path.read_text(encoding="utf-8"))
    assert not found, f"{path.name}: colores escritos a mano {found}; usa los de theme.css (docs/GUIA_HUCHA.md §12)"


def test_no_color_literals_in_python():
    """En el Python de la app tampoco. Excepción: app/db.py, que guarda el color antiguo de
    cada categoría en la columna `categories.color` (dato heredado que ya no se pinta)."""
    for path in sorted((ROOT / "app").rglob("*.py")):
        if path.name == "db.py":
            continue
        found = color_literals(path.read_text(encoding="utf-8"), quoted_hex_only=True)
        assert not found, f"{path.relative_to(ROOT)}: {found}"


def test_no_color_literals_in_rendered_pages(client):
    """Tampoco los que llegan desde los datos (color de categoría, tonos calculados en rutas)."""
    pages = {}
    for path, methods in app_routes(client.app):
        if "GET" in methods and "{" not in path and not path.startswith(("/docs", "/redoc", "/openapi")):
            r = client.get(path)
            if "text/html" in r.headers.get("content-type", ""):
                pages[path] = r.text
    assert len(pages) > 15
    for path, html in pages.items():
        body = html[html.index("</head>"):]
        assert not color_literals(body), f"{path}: {color_literals(body)[:5]}"
    assert "rgb(var(--rgb-cat-" in pages["/categorias"] and "rgb(var(--rgb-cat-" in pages["/movimientos"]


def test_every_variable_used_exists():
    """Cada --rgb-x / --c-x / --a-x que se usa en CSS o plantillas está definido."""
    defined_rgb = set(theme.palette("claro"))
    defined_a = set(theme.alphas("claro"))
    app_css = APP_CSS.read_text(encoding="utf-8")
    defined_c = set(re.findall(r"--c-([a-z-]+)\s*:", app_css))
    for path in TEMPLATES + [APP_CSS, APP_JS, TAILWIND_CSS]:
        text = path.read_text(encoding="utf-8")
        assert set(re.findall(r"var\(--rgb-([a-z0-9-]+)", text)) <= defined_rgb, path.name
        assert set(re.findall(r"var\(--a-([a-z0-9-]+)", text)) <= defined_a, path.name
        assert set(re.findall(r"var\(--c-([a-z-]+)", text)) <= defined_c, path.name


def test_theme_css_is_the_only_palette_and_is_linked_first(client):
    text = THEME_CSS.read_text(encoding="utf-8")
    assert not _HEX.search(re.sub(r"/\*.*?\*/", "", text, flags=re.S)) and not _FUNC.search(text)
    assert client.get("/static/theme.css").status_code == 200
    assert "color-scheme: light" in text and "color-scheme: dark" in text


def test_manifest_uses_the_light_background(client):
    manifest = json.loads(client.get("/static/manifest.webmanifest").text)
    assert manifest["background_color"] == manifest["theme_color"] == theme.hex_color("claro", "surface")
