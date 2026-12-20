"""Comprueba el contraste (WCAG 2.1) de los colores de app/static/theme.css en los DOS temas.

    python scripts/check_contrast.py            (desde la raíz; Python puro, sin dependencias)
    python scripts/check_contrast.py -v         enseña todas las parejas, no solo las que fallan

Para cada pareja (color de delante, color de fondo) que la app usa de verdad calcula la
razón de contraste y falla (código 1) si queda por debajo de:

    4,5 : 1   texto (AA)                                   -> TEXT
    3,0 : 1   cosas que no son texto: barras, iconos, anillos de foco, el pulgar del
              interruptor (WCAG 1.4.11)                    -> GRAPHIC

Si añades un color que se usa como texto, añade aquí su pareja. tests/test_tema.py
ejecuta `problems()` en cada pasada de pytest.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import theme  # noqa: E402

AA_TEXT = 4.5
AA_GRAPHIC = 3.0

SURFACES = ["surface", "surface-container-lowest", "surface-container-low", "surface-container",
            "surface-container-high", "surface-container-highest"]
CARDS = ["surface", "surface-container-low", "surface-container", "surface-container-high"]
HERO = ["hero-1", "hero-2", "hero-3"]

# (delante, fondos) — texto
TEXT: list[tuple[str, list[str]]] = [
    ("on-surface", SURFACES + HERO),                     # texto normal en cualquier nivel
    ("on-surface-variant", SURFACES + HERO),             # texto secundario en cualquier nivel
    ("on-surface-strong", ["surface-container"]),        # cifras resaltadas del asistente
    ("outline", CARDS),                                  # texto apagado (traspasos, notas al pie, placeholders)
    ("primary", CARDS + ["surface-container-lowest", "secondary-container"] + HERO),   # enlaces, cifras, pestaña activa, píldora menta
    ("on-primary", ["primary", "primary-container"]),    # botón principal (y al pasar el ratón), chip activo
    ("on-secondary-container", ["secondary-container", "hero-1", "hero-2"]),  # aviso menta, burbuja del usuario, sello de Inicio
    ("warning", CARDS),                                  # cifras y notas en ámbar
    ("error", CARDS),                                    # errores de formulario, botón de borrar
    ("on-warning-container", ["warning-container", "surface"]),      # aviso ámbar; chip «Datos de ejemplo»
    ("on-error-container", ["error-container"]),         # aviso rojo, botón de confirmar un borrado
    ("inverse-on-surface", ["inverse-surface"]),         # toast
    ("on-toast-error", ["toast-error"]),
    ("on-toast-warning", ["toast-warning"]),
]

# (delante, fondos) — no texto
GRAPHIC: list[tuple[str, list[str]]] = [
    ("primary", SURFACES),                               # barras de progreso, anillo de foco, gráficos
    ("warning", ["surface-container-highest", "surface-container"]),   # barra en ámbar sobre su carril
    ("error", ["surface-container-highest", "surface-container"]),     # barra en rojo
    ("outline", SURFACES),                               # pulgar/borde del interruptor, barras apagadas, iconos apagados
    ("secondary", ["surface-container-highest"]),        # tramo del reparto en Ajustes
    ("inverse-primary", ["inverse-surface"]),            # icono del toast
    ("toast-error-icon", ["toast-error"]),
    ("toast-warning-icon", ["toast-warning"]),
] + [("cat-" + key, ["surface-container-high", "surface-container"]) for key in theme.CATEGORY_KEYS]   # icono de categoría, anillo


def luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def pairs():
    for fg, backgrounds in TEXT:
        for bg in backgrounds:
            yield fg, bg, AA_TEXT, "texto"
    for fg, backgrounds in GRAPHIC:
        for bg in backgrounds:
            yield fg, bg, AA_GRAPHIC, "no texto"


def results(name: str) -> list[tuple[str, str, float, float, str]]:
    colors = theme.palette(name)
    return [(fg, bg, ratio(colors[fg], colors[bg]), minimum, kind) for fg, bg, minimum, kind in pairs()]


def problems(name: str) -> list[str]:
    """Parejas por debajo del mínimo en ese tema ('claro' u 'oscuro'); lista vacía = bien."""
    return [f"{name}: {fg} sobre {bg} = {value:.2f}:1 (minimo {minimum}:1, {kind})"
            for fg, bg, value, minimum, kind in results(name) if value < minimum]


def same_tokens() -> list[str]:
    """Nombres que están en una paleta y no en la otra."""
    light, dark = set(theme.palette("claro")), set(theme.palette("oscuro"))
    return sorted(light ^ dark)


def main(argv: list[str]) -> int:
    verbose = "-v" in argv
    failed = []
    for name in ("claro", "oscuro"):
        rows = results(name)
        bad = problems(name)
        failed += bad
        if verbose:
            for fg, bg, value, minimum, kind in rows:
                mark = "FALLA" if value < minimum else "ok   "
                print(f"{mark} {name:6} {value:5.2f}:1  (min {minimum})  {fg} sobre {bg}  [{kind}]")
        worst = min(rows, key=lambda row: row[2] / row[3])
        print(f"{name}: {len(rows)} parejas, {len(bad)} por debajo del minimo; la mas justa: "
              f"{worst[0]} sobre {worst[1]} = {worst[2]:.2f}:1 (minimo {worst[3]})")
    uneven = same_tokens()
    if uneven:
        failed.append("colores que solo estan en una paleta: " + ", ".join(uneven))
    for line in failed:
        print("FALLA:", line)
    print("contraste: todo bien" if not failed else f"contraste: {len(failed)} problema(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
