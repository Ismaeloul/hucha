"""Descarga las fuentes de Hucha para servirlas desde la propia app (app/static/fonts/).

    python scripts/fetch_fonts.py

ES LA ÚNICA PIEZA DE HUCHA QUE BAJA FICHEROS DE INTERNET, y solo cuando alguien la
ejecuta a mano. Pide a Google Fonts (fonts.googleapis.com, con un User-Agent de
navegador moderno para recibir woff2) las mismas fuentes que hoy carga _head.html:

    Red Hat Display 600 y 700            (latin + latin-ext)   licencia OFL 1.1
    Instrument Sans 400, 500 y 600       (latin + latin-ext)   licencia OFL 1.1
    Material Symbols Outlined variable   (FILL 0..1, wght 100..700)   licencia Apache 2.0

y guarda en app/static/fonts/ los .woff2 (de fonts.gstatic.com), un fonts.css con sus
@font-face (font-display: swap en el texto, block en los iconos) y los textos de las
licencias. La app solo carga esos ficheros locales, nunca nada de Google
(docs/GUIA_HUCHA.md §10). No envía ningún dato de Hucha.

Los ficheros descargados SÍ se suben a git: el servidor (y Umbrel) no deben necesitar red.
"""
from __future__ import annotations

import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

FONTS_DIR = Path(__file__).resolve().parent.parent / "app" / "static" / "fonts"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
CSS_HOST = "fonts.googleapis.com"
FILE_HOST = "fonts.gstatic.com"
LICENCE_HOST = "raw.githubusercontent.com"

# (nombre corto para los ficheros, URL del CSS, subconjuntos que se guardan; None = todos)
FAMILIES = [
    ("red-hat-display", "https://fonts.googleapis.com/css2?family=Red+Hat+Display:wght@600;700&display=swap",
     ("latin", "latin-ext")),
    ("instrument-sans", "https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600&display=swap",
     ("latin", "latin-ext")),
    ("material-symbols-outlined",
     "https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:wght,FILL@100..700,0..1&display=block",
     None),
]
LICENCES = [
    ("OFL-RedHatDisplay.txt", "https://raw.githubusercontent.com/google/fonts/main/ofl/redhatdisplay/OFL.txt"),
    ("OFL-InstrumentSans.txt", "https://raw.githubusercontent.com/google/fonts/main/ofl/instrumentsans/OFL.txt"),
    ("LICENSE-MaterialSymbols.txt",
     "https://raw.githubusercontent.com/google/material-design-icons/master/LICENSE"),
]

_BLOCK = re.compile(r"(?:/\*\s*([^*]+?)\s*\*/\s*)?(@font-face\s*\{[^}]*\})", re.S)
_URL = re.compile(r"url\((https://[^)\s]+)\)")


def get(url: str, host: str) -> bytes:
    if urlsplit(url).scheme != "https" or urlsplit(url).hostname != host:
        raise SystemExit(f"URL inesperada (se esperaba https://{host}/...): {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def main() -> int:
    FONTS_DIR.mkdir(parents=True, exist_ok=True)
    css_out = ["/* Fuentes de Hucha servidas desde la propia app. Generado por scripts/fetch_fonts.py: no editar a mano. */"]
    saved: dict[str, str] = {}          # URL de Google -> nombre local
    total = 0
    for short, css_url, subsets in FAMILIES:
        css = get(css_url, CSS_HOST).decode("utf-8")
        blocks = _BLOCK.findall(css)
        if not blocks:
            raise SystemExit(f"Google Fonts no ha devuelto ningún @font-face para {short}.")
        kept = 0
        for subset, block in blocks:
            subset = subset.strip() or "all"
            if subsets is not None and subset not in subsets:
                continue
            urls = _URL.findall(block)
            if len(urls) != 1 or not urlsplit(urls[0]).path.endswith(".woff2"):
                raise SystemExit(f"Bloque inesperado en el CSS de {short} ({subset}): se esperaba un solo .woff2.")
            url = urls[0]
            if url not in saved:
                weight = re.search(r"font-weight:\s*([^;]+);", block)
                tag = re.sub(r"[^0-9a-z]+", "-", (weight.group(1) if weight else "var").lower()).strip("-")
                name = f"{short}-{tag}-{subset}.woff2"
                if name in saved.values():       # la misma fuente variable sirve a varios pesos
                    name = f"{short}-{tag}-{subset}-{len(saved)}.woff2"
                data = get(url, FILE_HOST)
                if data[:4] != b"wOF2":
                    raise SystemExit(f"{url} no es un fichero woff2.")
                (FONTS_DIR / name).write_bytes(data)
                saved[url] = name
                total += len(data)
                print(f"{name}: {len(data)} bytes")
            css_out.append(f"/* {subset} */\n" + block.replace(f"url({url})", f'url("{saved[url]}")'))
            kept += 1
        if not kept:
            raise SystemExit(f"Ningún bloque de {short} coincide con los subconjuntos {subsets}.")
        # Lo que no es @font-face (la regla .material-symbols-outlined con sus ligaduras) se conserva tal cual.
        rest = re.sub(r"/\*.*?\*/", "", _BLOCK.sub("", css), flags=re.S).strip()
        if rest:
            if "url(" in rest or "@import" in rest:
                raise SystemExit(f"El CSS de {short} trae referencias que no se esperaban.")
            css_out.append(rest)
    for name, url in LICENCES:
        text = get(url, LICENCE_HOST)
        (FONTS_DIR / name).write_bytes(text)
        print(f"{name}: {len(text)} bytes")
    final = "\n\n".join(css_out) + "\n"
    if "http://" in final or "https://" in final:
        raise SystemExit("fonts.css todavía apunta fuera: no se escribe.")
    (FONTS_DIR / "fonts.css").write_text(final, encoding="utf-8", newline="\n")       # lo último: activa el modo local
    print(f"fonts.css escrito. {len(saved)} ficheros de fuente, {total} bytes. "
          "Arranca la app y comprueba que los iconos y los textos se ven igual.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
