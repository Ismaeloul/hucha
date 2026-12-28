"""Quién puede hablar con el servidor: un solo iPhone, el emparejado.

No hay contraseña ni sesión que robar. Cada petición va firmada con una llave que está en el chip
seguro del iPhone; aquí solo se guarda la mitad pública. La firma cubre el método, la dirección, la
hora, un número de un solo uso y el contenido, así que no se puede cambiar ni repetir.

Para emparejar hace falta un código de un solo uso, que se saca en el panel de control (panel.py).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

from . import sobre
from .almacen import Almacen
from .sobre import Maestra

MARGEN = 120                      # segundos de diferencia admitidos entre los dos relojes
CADUCA = 15 * 60                  # lo que vale un código para emparejar
ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"      # sin I, L, O, 0 ni 1
NONCE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


class Rechazo(Exception):
    def __init__(self, codigo: str, estado: int = 401):
        self.codigo, self.estado = codigo, estado
        super().__init__(codigo)


def mensaje(metodo: str, ruta: str, fecha: str, nonce: str, cuerpo: bytes | str) -> bytes:
    """Lo que se firma. `ruta` incluye lo que va detrás de «?»; `cuerpo`, el contenido o ya su SHA-256."""
    huella = cuerpo if isinstance(cuerpo, str) else hashlib.sha256(cuerpo).hexdigest()
    return "\n".join(("hucha1", metodo.upper(), ruta, fecha, nonce, huella)).encode()


class Acceso:
    def __init__(self, almacen: Almacen, reloj=time.time):
        self.almacen, self.reloj = almacen, reloj

    @property
    def emparejado(self) -> bool:
        return self.almacen.leer("firma") is not None

    # ── códigos ──
    def codigo_nuevo(self) -> str:
        """Crea el código de emparejar (deja sin valor el anterior). Vale 15 minutos y una sola vez."""
        codigo = "".join(secrets.choice(ALFABETO) for _ in range(20))
        hasta = int(self.reloj()) + CADUCA
        with self.almacen as a:
            a.poner("codigo", hashlib.sha256(codigo.encode()).digest())
            a.poner("codigo_hasta", str(hasta).encode())
        return "-".join(codigo[i:i + 5] for i in range(0, 20, 5))

    def comprobar_codigo(self, codigo: str) -> None:
        guardado = self.almacen.leer("codigo")
        hasta = int(self.almacen.leer("codigo_hasta") or b"0")
        limpio = re.sub(r"[^A-Z0-9]", "", codigo.upper())
        bien = guardado is not None and hmac.compare_digest(hashlib.sha256(limpio.encode()).digest(), guardado)
        if not bien or self.reloj() > hasta:
            raise Rechazo("CODIGO", 403)

    # ── firmas ──
    def comprobar_firma(self, publica: bytes | None, metodo: str, ruta: str, cabeceras, cuerpo: bytes | str) -> None:
        fecha, nonce = cabeceras.get("x-hucha-fecha", ""), cabeceras.get("x-hucha-nonce", "")
        try:
            firma = bytes.fromhex(cabeceras.get("x-hucha-firma", ""))
        except ValueError:
            raise Rechazo("FIRMA") from None
        if publica is None or not re.fullmatch(r"[0-9]{1,12}", fecha) or not NONCE.match(nonce) \
                or not sobre.firma_valida(publica, firma, mensaje(metodo, ruta, fecha, nonce, cuerpo)):
            raise Rechazo("FIRMA")
        ahora = int(self.reloj())
        if abs(ahora - int(fecha)) > MARGEN:
            raise Rechazo("HORA")
        if not self.almacen.estrenar(nonce, int(fecha) + MARGEN + 1, ahora):
            raise Rechazo("REPETIDA")

    # ── emparejar ──
    def emparejar(self, codigo: str, firma: bytes, datos: bytes, maestra: Maestra, recuperacion: bytes) -> None:
        """Deja `firma` como el ÚNICO iPhone que puede entrar. Si ya había datos, quien llega tiene que
        traer las mismas llaves de antes (salen del código de recuperación): el código del registro,
        por sí solo, no basta para quedarse con ellos."""
        sobre.leer_publica(firma)
        sobre.leer_publica(datos)
        with self.almacen as a:
            self.comprobar_codigo(codigo)       # dentro: un código no puede servir dos veces a la vez
            antes = a.leer("comprobacion")
            if antes is not None and not (maestra.coincide(antes) and hmac.compare_digest(a.leer("datos"), datos)):
                raise Rechazo("OTRAS_LLAVES", 409)
            a.poner("firma", firma)
            a.poner("datos", datos)
            a.poner("comprobacion", maestra.comprobacion)
            a.poner("recuperacion", recuperacion)
            a.poner("codigo", None)
            a.poner("codigo_hasta", None)

    def desvincular(self) -> None:
        """Ese iPhone deja de poder entrar (perdido, vendido…). Los datos se quedan, cerrados: para volver a
        usarlos hace falta un código nuevo y las llaves de antes, que salen del código de recuperación."""
        self.almacen.poner("firma", None)
