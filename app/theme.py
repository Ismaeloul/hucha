"""Tema de la app: claro, oscuro o el del dispositivo.

Los colores viven en un único sitio, app/static/theme.css (dos paletas con los
mismos nombres). Este módulo solo los LEE: para la etiqueta <meta name="theme-color">,
para el color de cada categoría y para scripts/check_contrast.py.

    theme.current()            -> 'claro' | 'oscuro' | 'auto'   (ajuste `theme`)
    theme.palette('claro')     -> {'primary': (0, 106, 72), ...}
    theme.hex_color('oscuro', 'surface') -> color de ese nombre en notación web
    theme.category_color(key)  -> 'rgb(var(--rgb-cat-comida))' (para style="color: ...")
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

THEME_CSS = Path(__file__).resolve().parent / "static" / "theme.css"

THEMES = ("claro", "oscuro", "auto")
DEFAULT = "claro"
LABELS = {"claro": "Claro", "oscuro": "Oscuro", "auto": "Automático"}
SETTING = "theme"

# Selector de cada paleta dentro de theme.css.
_SELECTORS = {"claro": ":root", "oscuro": 'html[data-tema="oscuro"]'}
_VAR = re.compile(r"--rgb-([a-z0-9-]+)\s*:\s*(\d{1,3})\s+(\d{1,3})\s+(\d{1,3})\s*;")
_ALPHA = re.compile(r"--a-([a-z0-9-]+)\s*:\s*([0-9.]+)\s*;")

CATEGORY_KEYS = ("comida", "suscripciones", "transporte", "ocio", "hogar", "ropa", "salud", "familia", "otros")


def normalize(value: str | None) -> str:
    """Cualquier cosa -> un tema válido (lo desconocido es el de por defecto)."""
    value = (value or "").strip().lower()
    return value if value in THEMES else DEFAULT


def current() -> str:
    """El tema elegido en Ajustes. No es un secreto: /entrar también lo usa."""
    from . import repo
    try:
        return normalize(repo.get_setting(SETTING, DEFAULT))
    except Exception:                      # base aún sin crear: la pantalla se pinta igual
        return DEFAULT


def resolved(theme: str) -> str:
    """El tema que pinta el servidor: 'auto' sale en claro y el script de _head.html
    lo cambia a oscuro antes del primer pintado si el dispositivo lo pide."""
    return "oscuro" if theme == "oscuro" else "claro"


def _block(css: str, selector: str) -> str:
    start = css.index(selector + " {")
    return css[start:css.index("}", start)]


@lru_cache(maxsize=4)
def _parsed(mtime: float) -> dict[str, dict]:
    css = re.sub(r"/\*.*?\*/", "", THEME_CSS.read_text(encoding="utf-8"), flags=re.S)
    out: dict[str, dict] = {}
    for name, selector in _SELECTORS.items():
        block = _block(css, selector)
        out[name] = {
            "colors": {k: (int(r), int(g), int(b)) for k, r, g, b in _VAR.findall(block)},
            "alphas": {k: float(v) for k, v in _ALPHA.findall(block)},
        }
    return out


def _data() -> dict[str, dict]:
    return _parsed(THEME_CSS.stat().st_mtime)


def palette(theme: str) -> dict[str, tuple[int, int, int]]:
    """Los colores de un tema ('claro' u 'oscuro'): nombre -> (r, g, b)."""
    return dict(_data()[resolved(theme)]["colors"])


def alphas(theme: str) -> dict[str, float]:
    return dict(_data()[resolved(theme)]["alphas"])


def hex_color(theme: str, name: str) -> str:
    r, g, b = _data()[resolved(theme)]["colors"][name]
    return f"#{r:02X}{g:02X}{b:02X}"


def meta_color(theme: str) -> str:
    """Color de la barra del navegador / de estado: el fondo de la página."""
    return hex_color(theme, "surface")


def category_color(key: str | None) -> str:
    """Color CSS de una categoría, igual de legible en los dos temas. Sale de la CLAVE
    de la categoría (la columna `categories.color` es antigua y ya no se pinta)."""
    key = key if key in CATEGORY_KEYS else "otros"
    return f"rgb(var(--rgb-cat-{key}))"
