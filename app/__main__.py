"""Arranca Hucha: `python -m app`.

Es la forma recomendada de arrancarla en un servidor (un contenedor, Umbrel), porque deja
puestas las opciones seguras de uvicorn:

* sin `proxy_headers`: por defecto uvicorn se cree la cabecera X-Forwarded-For de cualquier
  conexión que venga de 127.0.0.1 y cambia con ella la dirección del cliente; quién es un
  proxy de confianza lo decide solo Hucha (HUCHA_TRUSTED_PROXIES, ver app/auth.py);
* sin registro de accesos (las direcciones visitadas no se escriben en ningún sitio), salvo
  que se pida con HUCHA_ACCESS_LOG=1;
* un solo proceso: el programador de sincronizaciones, las copias y el freno de intentos
  cuentan con ello;
* sin la cabecera `Server`.

HUCHA_HOST (por defecto 127.0.0.1: solo este ordenador; en un contenedor, 0.0.0.0) y
HUCHA_PORT (por defecto 8765) dicen dónde escucha.
"""
from __future__ import annotations

import os


def options() -> dict:
    """Las opciones con las que se arranca uvicorn (aparte, para poder probarlas)."""
    try:
        port = int(os.environ.get("HUCHA_PORT", "").strip() or 8765)
    except ValueError:
        port = 8765
    if not 1 <= port <= 65535:
        port = 8765
    return {
        "host": os.environ.get("HUCHA_HOST", "").strip() or "127.0.0.1",
        "port": port,
        "proxy_headers": False,
        "access_log": os.environ.get("HUCHA_ACCESS_LOG", "").strip() == "1",
        "server_header": False,
        "workers": 1,
    }


def main() -> None:
    import uvicorn
    uvicorn.run("app.main:app", **options())


if __name__ == "__main__":
    main()
