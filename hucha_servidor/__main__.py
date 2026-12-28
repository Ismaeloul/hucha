"""python -m hucha_servidor            arranca el servidor
python -m hucha_servidor emparejar  da un código para emparejar un iPhone (vale 15 minutos)
python -m hucha_servidor panel      borra la contraseña y las passkeys del panel y da un código para crearlo otra vez"""
import logging
import os
import sys

import uvicorn

from .app import desde_entorno


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    servidor = desde_entorno()
    if sys.argv[1:] == ["emparejar"]:
        print(servidor.acceso.codigo_nuevo())
        return
    if sys.argv[1:] == ["panel"]:
        print(servidor.panel.borrar())
        return
    # Sin registro de accesos: en /banco/vuelta la dirección lleva el código del banco.
    uvicorn.run(servidor.web(), host=os.environ.get("HUCHA_ESCUCHA", "127.0.0.1"),
                port=int(os.environ.get("HUCHA_PUERTO", "8000")), access_log=False, server_header=False,
                log_config=None, proxy_headers=False, limit_concurrency=200)


if __name__ == "__main__":
    main()
