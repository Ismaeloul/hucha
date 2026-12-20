"""Genera los iconos PNG de Hucha a partir del mismo dibujo que app/static/icon.svg.

    python scripts/make_icons.py

Escribe app/static/icon-192.png, icon-512.png y apple-touch-icon.png (180 px).
Python puro (sin Pillow ni Node): cada figura del SVG se pinta con su distancia
exacta al borde, así los contornos salen suavizados. Si cambias icon.svg, repite
aquí el cambio (las figuras están copiadas a mano más abajo) y vuelve a ejecutarlo.
"""
import math
import struct
import zlib
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
VIEWBOX = 512.0


def _rgb(hex_color: str) -> tuple[int, int, int]:
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


def _circle(cx, cy, r):
    return lambda x, y: math.hypot(x - cx, y - cy) - r


def _ring(cx, cy, r, width):
    return lambda x, y: abs(math.hypot(x - cx, y - cy) - r) - width / 2


def _segment(ax, ay, bx, by, width):
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy

    def distance(x, y):
        t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length2))
        return math.hypot(x - ax - t * dx, y - ay - t * dy) - width / 2
    return distance


def _capsule(x0, y0, w, h):
    """Rectángulo con los extremos redondos (rx = h/2)."""
    r = h / 2
    return _segment(x0 + r, y0 + r, x0 + w - r, y0 + r, h)


# Las figuras de icon.svg, de abajo arriba: (distancia con signo en unidades del viewBox, color).
# La flecha del SVG lleva rotate(180 256 286): aquí ya está girada (x -> 512 - x, y -> 572 - y).
SHAPES = [
    (_circle(256, 256, 168), _rgb("#16211B")),
    (_capsule(176, 150, 160, 26), _rgb("#5AF0B3")),
    (_circle(256, 286, 82), _rgb("#5AF0B3")),
    (_ring(256, 286, 56, 12), _rgb("#003825")),
    (_segment(256, 258, 256, 314, 12), _rgb("#003825")),
    (_segment(276, 290, 256, 314, 12), _rgb("#003825")),
    (_segment(256, 314, 236, 290, 12), _rgb("#003825")),
]
BACKGROUND = _rgb("#0E1511")


def render(size: int) -> bytes:
    scale = VIEWBOX / size
    rows = bytearray()
    for py in range(size):
        rows.append(0)                                  # filtro PNG «ninguno»
        y = (py + 0.5) * scale
        for px in range(size):
            x = (px + 0.5) * scale
            r, g, b = BACKGROUND
            for distance, (cr, cg, cb) in SHAPES:
                cover = 0.5 - distance(x, y) / scale    # 1 dentro, 0 fuera, rampa de un píxel en el borde
                if cover <= 0:
                    continue
                cover = min(cover, 1.0)
                r += (cr - r) * cover
                g += (cg - g) * cover
                b += (cb - b) * cover
            rows += bytes((round(r), round(g), round(b)))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)       # 8 bits, RGB, sin transparencia
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) \
        + chunk(b"IEND", b"")


def main() -> None:
    for name, size in [("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)]:
        data = render(size)
        (STATIC / name).write_bytes(data)
        print(f"{name}: {size}x{size}, {len(data)} bytes")


if __name__ == "__main__":
    main()
