"""Comprueba que app/static/tailwind.css tiene TODAS las clases que la app usa al pintarse.

    npm run css
    python scripts/check_css.py            (desde la raíz del repositorio, con el Python del proyecto)

Qué hace:
  1. Arranca la app sobre bases de datos temporales (nunca data/hucha.db) y pinta todas
     las pantallas GET con datos de ejemplo y con la base vacía, ya identificado; /entrar
     en sus dos estados; las rutas con parámetros (hojas de edición, detalle) con ids
     reales, y los formularios enviados vacíos (los 422 que se alcanzan sin más).
  2. Guarda ese HTML en una carpeta temporal y lanza una SEGUNDA compilación de Tailwind
     cuyo contenido es solo ese HTML.
  3. Falla (código 1) listando cada clase que sale en la segunda compilación y no está en
     app/static/tailwind.css: una clase usada al pintar que la compilación real no encontró
     (casi siempre porque se monta a trozos: escribe el nombre entero o añádela a
     `safelist` en tailwind.config.js, y repite `npm run css`).

  python scripts/check_css.py --render-only   solo el paso 1 (no necesita Node); dice cuántas páginas pinta.

Códigos de salida: 0 bien, 1 faltan clases, 2 no se puede comprobar (falta `npm install`
o falta tailwind.css).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REAL_CSS = ROOT / "app" / "static" / "tailwind.css"
SOURCE_CSS = ROOT / "app" / "static" / "tailwind.src.css"
CONFIG = ROOT / "tailwind.config.js"
PASSWORD = "comprobar-css"
# Valores que se prueban en las rutas con parámetros (además de los ids que haya en la base).
EXTRA_VALUES = ["revolut", "swile", "boursobank", "lep", "livret_a", "comida", "sin_categoria"]


def _routes(app) -> list[tuple[str, set[str]]]:
    found = []

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
            elif getattr(route, "path", None) is not None and getattr(route, "methods", None):
                found.append((route.path, set(route.methods)))

    walk(app.routes)
    return found


def _ids() -> list[str]:
    """Algunos ids reales de cada tabla, para rellenar /cosa/{id}/editar."""
    from app import db
    values: list[str] = []
    with db.connect() as con:
        for table in ("transactions", "subscriptions", "deferred_plans", "savings_withdrawals", "categories"):
            rows = con.execute(f"SELECT id FROM {table} ORDER BY id").fetchall()
            picked = rows[:2] + rows[-2:]
            values += [str(r[0]) for r in picked]
    return list(dict.fromkeys(values + ["1"] + EXTRA_VALUES))


def _is_page(response) -> bool:
    return "text/html" in response.headers.get("content-type", "") and 'id="view"' in response.text


def render_state(name: str, demo: bool, out_dir: Path, db_dir: Path) -> int:
    """Pinta todo lo alcanzable en un estado de la base y lo guarda. Devuelve cuántas páginas."""
    os.environ["HUCHA_DB"] = str(db_dir / f"{name}.db")
    from fastapi.testclient import TestClient

    from app import auth, db, seed
    from app.main import app
    from app.web import with_toast

    if demo:
        seed.load_demo()
    else:
        db.init()
        seed.ensure_accounts()
        seed.clear_demo()
    count = 0

    def save(label: str, response) -> None:
        nonlocal count
        if _is_page(response):
            count += 1
            safe = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:120]
            (out_dir / f"{name}-{count:03d}-{safe}.html").write_text(response.text, encoding="utf-8")

    routes = _routes(app)
    with TestClient(app) as client:
        if not demo:
            seed.clear_demo()          # el arranque carga los datos de ejemplo en una base sin cuentas
        # /entrar sin contraseña creada y con ella, sin sesión
        save("entrar-crear", client.get("/entrar"))
        save("entrar-crear-422", client.post("/entrar", data={"password": "1", "repeat": "2"}))
        auth.set_password(PASSWORD)
        save("entrar", client.get("/entrar?next=/ahorro"))
        save("entrar-422", client.post("/entrar", data={"password": "no-es-esta"}))
        for _ in range(auth.FREE_FAILURES):      # el freno: la página 429 ofrece el código de desbloqueo
            espera = client.post("/entrar", data={"password": "no-es-esta"})
        save("entrar-429", espera)
        with db.connect() as con:
            con.execute("DELETE FROM login_attempts")

        def login():
            client.cookies.set(auth.COOKIE, auth.create_session("check_css"))

        login()
        values = _ids()
        for path, methods in sorted(routes):
            if "GET" not in methods or path in ("/entrar", "/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
                continue
            if "{" not in path:
                save("get" + path, client.get(path))
                save("get-toast" + path, client.get(with_toast(path, "Guardado", "aviso")))
                continue
            for value in values:
                response = client.get(re.sub(r"\{[^}]+\}", value, path))
                if response.status_code == 200:
                    save(f"get{path}-{value}", response)
        # Formularios enviados vacíos: solo interesan los que vuelven a pintarse con error (422).
        # Van al final porque algunos POST cambian datos de esta base temporal.
        for path, methods in sorted(routes):
            if "POST" not in methods or path in ("/entrar", "/salir"):
                continue
            targets = [path] if "{" not in path else [re.sub(r"\{[^}]+\}", v, path) for v in values]
            for target in targets:
                response = client.post(target, data={}, follow_redirects=False)
                if response.status_code == 401:
                    login()
                elif response.status_code in (400, 422):
                    save("post" + target, response)
    return count


def render_all(out_dir: Path, db_dir: Path) -> int:
    os.environ["HUCHA_OFFLINE"] = "1"
    os.environ["HUCHA_DEV"] = "1"
    os.environ["HUCHA_ALLOWED_HOSTS"] = "testserver"     # el nombre con el que llama TestClient
    sys.path.insert(0, str(ROOT))
    return render_state("demo", True, out_dir, db_dir) + render_state("vacia", False, out_dir, db_dir)


# ───────────────────────── comparación de CSS ─────────────────────────

_CLASS = re.compile(r"\.((?:\\.|[A-Za-z0-9_-])+)")


def css_classes(text: str) -> set[str]:
    """Nombres de clase que aparecen en los selectores de una hoja de estilos."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    classes: set[str] = set()
    start = 0
    for match in re.finditer(r"[{}]", text):
        if match.group() == "{":
            prelude = text[start:match.start()].strip()
            if prelude and not prelude.startswith("@"):
                for name in _CLASS.findall(prelude):
                    classes.add(re.sub(r"\\(.)", r"\1", name))
        start = match.end()
    return classes


def tailwind_bin() -> Path | None:
    name = "tailwindcss.cmd" if os.name == "nt" else "tailwindcss"
    path = ROOT / "node_modules" / ".bin" / name
    return path if path.exists() else None


def build_from(html_dir: Path, work: Path) -> str:
    config = work / "tailwind.check.config.js"
    config.write_text(
        "const base = require(%s);\n"
        "module.exports = { ...base, content: [%s], safelist: [] };\n"
        % (json.dumps(str(CONFIG)), json.dumps(str(html_dir).replace("\\", "/") + "/*.html")),
        encoding="utf-8")
    out = work / "check.css"
    done = subprocess.run([str(tailwind_bin()), "-c", str(config), "-i", str(SOURCE_CSS), "-o", str(out)],
                          cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode != 0 or not out.exists():
        print(done.stdout[-2000:], done.stderr[-2000:], sep="\n", file=sys.stderr)
        raise SystemExit(2)
    return out.read_text(encoding="utf-8")


def main(argv: list[str]) -> int:
    render_only = "--render-only" in argv
    work = Path(tempfile.mkdtemp(prefix="hucha-css-"))
    try:
        html_dir = work / "html"
        html_dir.mkdir()
        pages = render_all(html_dir, work)
        print(f"Páginas pintadas: {pages}")
        if pages < 40:
            print("Demasiado pocas páginas: algo falla al pintar la app.", file=sys.stderr)
            return 2
        if render_only:
            return 0
        if tailwind_bin() is None:
            print("Falta Tailwind: ejecuta `npm install` en la raíz del repositorio.", file=sys.stderr)
            return 2
        if not REAL_CSS.exists():
            print("Falta app/static/tailwind.css: ejecuta `npm run css`.", file=sys.stderr)
            return 2
        real = css_classes(REAL_CSS.read_text(encoding="utf-8"))
        needed = css_classes(build_from(html_dir, work))
        missing = sorted(needed - real)
        print(f"Clases en tailwind.css: {len(real)}. Clases usadas al pintar: {len(needed)}.")
        if missing:
            print(f"FALTAN {len(missing)} clases en app/static/tailwind.css:", file=sys.stderr)
            for name in missing:
                print("  ." + name, file=sys.stderr)
            print("Escribe el nombre completo de la clase en la plantilla (o añádela a `safelist` en "
                  "tailwind.config.js) y repite `npm run css`.", file=sys.stderr)
            return 1
        print("Bien: no falta ninguna clase.")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
