"""Todo local: ninguna página pide nada a otro servidor (ni CDN ni fuentes). Estilos
(app/static/tailwind.css, theme.css, app.css) y fuentes (app/static/fonts/) son ficheros propios."""
import re

from tests.conftest import app_routes

_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>", re.S)
_ATTR = re.compile(r"""\b(src|href|srcset|poster|data|action|formaction|content)\s*=\s*("([^"]*)"|'([^']*)')""", re.S)
_ABSOLUTE = re.compile(r"""(?:https?:)?//([A-Za-z0-9.-]+\.[A-Za-z]{2,})""")
_CSS_URL = re.compile(r"""(?:url\(\s*['"]?|@import\s+['"])((?:https?:)?//[^'")\s]+)""")


def external_hosts(html: str) -> set[str]:
    """Hosts de fuera a los que el navegador pediría algo al abrir la página.
    Un enlace <a href> no cuenta: solo se abre si el usuario lo pulsa."""
    hosts = set()
    for tag, attrs in _TAG.findall(html):
        tag = tag.lower()
        for name, _quoted, v1, v2 in _ATTR.findall(attrs):
            value = (v1 or v2).strip()
            name = name.lower()
            if tag == "a" and name == "href":
                continue
            if name == "content" and tag != "meta":
                continue
            if name == "content" and not re.match(r"\s*\d*\s*;?\s*url=", value, re.I):
                continue                                     # solo <meta http-equiv="refresh" content="0; url=...">
            if name == "action" and tag == "form":
                pass                                         # un formulario hacia fuera también cuenta
            for part in (value.split(",") if name == "srcset" else [value]):
                m = _ABSOLUTE.match(part.strip().split("url=")[-1])
                if m:
                    hosts.add(m.group(1).lower())
    for url in _CSS_URL.findall(html):
        m = _ABSOLUTE.match(url)
        if m:
            hosts.add(m.group(1).lower())
    return hosts


def test_scanner_finds_what_it_should():
    html = """<link rel="stylesheet" href="https://a.example/x.css"><script src="//b.example/x.js"></script>
      <img srcset="/x.png 1x, https://c.example/x.png 2x"><a href="https://link.example/">clic</a>
      <style>@import "https://d.example/x.css"; .x { background: url(https://e.example/x.png) }</style>
      <link rel="preconnect" href="https://f.example" crossorigin><form action="https://g.example/p"></form>
      <img src="/static/icon.svg"><a href="/ajustes">x</a><div style="background:url('http://h.example/i.png')"></div>"""
    assert external_hosts(html) == {"a.example", "b.example", "c.example", "d.example", "e.example", "f.example",
                                    "g.example", "h.example"}


def _pages(client) -> dict[str, str]:
    pages = {}
    for path, methods in app_routes(client.app):
        if "GET" in methods and "{" not in path and path not in ("/docs", "/redoc", "/openapi.json",
                                                                 "/docs/oauth2-redirect"):
            r = client.get(path)
            if "text/html" in r.headers.get("content-type", ""):
                pages[path] = r.text
    return pages


def test_no_page_loads_anything_from_outside(client, anon_client, fresh_client):
    pages = _pages(client)
    assert len(pages) > 15
    pages["/entrar (sin sesión)"] = anon_client.get("/entrar").text
    pages["/entrar (crear)"] = fresh_client.get("/entrar").text
    pages["422"] = client.post("/suscripciones/nueva", data={"name": ""}).text
    for where, html in pages.items():
        extra = external_hosts(html)
        assert not extra, f"{where} carga recursos de fuera: {sorted(extra)}"
        assert "cdn.tailwindcss.com" not in html and "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html, where


def test_static_files_do_not_point_outside(client):
    from app import web
    for path in sorted(web.STATIC_DIR.rglob("*")):
        if path.suffix not in (".css", ".js", ".webmanifest", ".svg") or path.name == "tailwind.src.css":
            continue
        text = path.read_text(encoding="utf-8")
        # el espacio de nombres del SVG no es una petición (tampoco dentro de un data: de tailwind.css)
        text = re.sub(r'xmlns(:\w+)?=("|\'|%27|%22)http://www\.w3\.org/[\w/.]*("|\'|%27|%22)', "", text)
        if path.suffix == ".css":
            text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)        # comentarios (el aviso de licencia de Tailwind)
        if path.suffix == ".js":
            text = re.sub(r"/\*.*?\*/|(?<![:'\"\\])//[^\n]*", "", text, flags=re.S)       # comentarios
        hosts = {m.group(1).lower() for m in re.finditer(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})", text)}
        assert not hosts, f"{path.name} menciona {sorted(hosts)}"


def test_csp_names_no_outside_host(client, anon_client):
    for r in (client.get("/"), anon_client.get("/entrar"), client.get("/static/app.css"), client.get("/no-existe")):
        csp = r.headers["content-security-policy"]
        assert "https://" not in csp and "http://" not in csp
        assert not re.findall(r"[A-Za-z0-9-]+\.[A-Za-z]{2,}", csp), csp          # ningún nombre de host
        assert "script-src 'self' 'unsafe-inline';" in csp
        assert "style-src 'self' 'unsafe-inline';" in csp and "font-src 'self';" in csp
        assert csp.endswith("form-action 'self' https:")


def test_local_stylesheets_and_fonts_are_served(client):
    """Las páginas enlazan los ficheros locales, en su orden, y esos ficheros existen."""
    from app import web
    html = client.get("/").text
    order = [html.index(name) for name in ("/static/fonts/fonts.css", "/static/theme.css", "/static/app.css",
                                           "/static/tailwind.css", "/static/app.js")]
    assert order == sorted(order)          # tailwind.css va después de app.css; theme.css antes de los dos
    for name in ("tailwind.css", "theme.css", "app.css", "fonts/fonts.css"):
        assert (web.STATIC_DIR / name).is_file(), name
        assert client.get(f"/static/{name}").status_code == 200
    fonts = (web.STATIC_DIR / "fonts" / "fonts.css").read_text(encoding="utf-8")
    files = re.findall(r"url\(['\"]?([^'\")]+)", fonts)
    assert files
    for ref in files:
        assert not re.match(r"(https?:)?//", ref), ref
        assert (web.STATIC_DIR / "fonts" / ref.split("/")[-1].split("?")[0]).is_file(), ref
    assert not hasattr(web, "local_css") and not hasattr(web, "local_fonts")      # ya no hay modo «de fuera»


def test_icons_and_manifest(client):
    import json
    import struct
    manifest = json.loads(client.get("/static/manifest.webmanifest").text)
    declared = {(i["src"], i["sizes"]) for i in manifest["icons"]}
    for name, size in [("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)]:
        r = client.get(f"/static/{name}")
        assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n", name
        assert struct.unpack(">II", r.content[16:24]) == (size, size), name
    assert ("/static/icon-192.png", "192x192") in declared and ("/static/icon-512.png", "512x512") in declared
    html = client.get("/").text
    assert 'rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png"' in html
