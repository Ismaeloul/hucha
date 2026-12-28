"""Todo el cifrado del servidor. No hay cifrado propio: HPKE (RFC 9180), HKDF, HMAC y AES-GCM.

Dos llaves, y ninguna está escrita en el disco del Umbrel de forma que se pueda leer:

* La llave de DATOS es un par P-256 que crea el iPhone. Aquí solo llega la mitad pública: con ella
  se puede cerrar un sobre, pero no abrirlo. Ni el servidor puede releer lo que ya ha guardado.
* La llave MAESTRA (32 bytes) también la crea el iPhone. Vive SOLO en la memoria del servidor y
  protege lo que él sí necesita usar (permisos de los bancos, sesión de Swile). Si el Umbrel se
  reinicia, se pierde y el servidor queda cerrado hasta que el iPhone la vuelve a mandar.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, hpke
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# En CryptoKit: HPKE.Ciphersuite.P256_SHA256_AES_GCM_256
_SUITE = hpke.Suite(hpke.KEM.P256, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)
INFO = b"hucha/caja/1/"
BLOQUE = 512                # los sobres miden múltiplos de esto: el tamaño no delata el contenido
LARGO_PUBLICA = 65          # x963Representation: 0x04 + X + Y


def leer_publica(datos: bytes) -> ec.EllipticCurvePublicKey:
    """Llave pública P-256 en formato X9.63 sin comprimir. ValueError si no es un punto válido."""
    if len(datos) != LARGO_PUBLICA or datos[0] != 4:
        raise ValueError("llave pública no válida")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), datos)


def _json(obj: Any) -> bytes:
    # «replace»: un banco puede cortar un emoji por la mitad, y eso no se puede codificar.
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8", "replace")


def rellenar(texto: bytes) -> bytes:
    """4 bytes con el largo (big endian) + texto + ceros hasta un múltiplo de BLOQUE."""
    cuerpo = len(texto).to_bytes(4, "big") + texto
    return cuerpo + bytes(-len(cuerpo) % BLOQUE)


def quitar_relleno(cuerpo: bytes) -> bytes:
    largo = int.from_bytes(cuerpo[:4], "big")
    if largo > len(cuerpo) - 4:
        raise ValueError("sobre mal formado")
    return cuerpo[4:4 + largo]


def cerrar(publica: bytes, ref: str, obj: Any) -> bytes:
    """Cierra `obj` para la llave de datos: 65 bytes de llave efímera + texto cifrado.
    `ref` va dentro del `info` de HPKE: un sobre cambiado de sitio no se abre."""
    return _SUITE.encrypt(rellenar(_json(obj)), leer_publica(publica), INFO + ref.encode())


def abrir(privada: ec.EllipticCurvePrivateKey, ref: str, sobre: bytes) -> Any:
    """Lo que hace el iPhone. El servidor no la usa nunca (no tiene la llave): es para las pruebas."""
    return json.loads(quitar_relleno(_SUITE.decrypt(sobre, privada, INFO + ref.encode())))


def firma_valida(publica: bytes, firma: bytes, mensaje: bytes) -> bool:
    """ECDSA P-256 con SHA-256, firma en DER (`derRepresentation`)."""
    try:
        leer_publica(publica).verify(firma, mensaje, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError):
        return False


class Maestra:
    """Lo que se puede hacer mientras el iPhone tiene el servidor abierto."""

    def __init__(self, llave: bytes):
        if len(llave) != 32:
            raise ValueError("la llave maestra mide 32 bytes")
        self._secretos = AESGCM(self._derivar(llave, b"secretos"))
        self._ids = self._derivar(llave, b"ids")
        self.comprobacion = self._derivar(llave, b"comprobacion")   # se guarda: no permite volver atrás

    @staticmethod
    def _derivar(llave: bytes, uso: bytes) -> bytes:
        return HKDF(hashes.SHA256(), 32, None, b"hucha/maestra/1/" + uso).derive(llave)

    def coincide(self, guardada: bytes) -> bool:
        return hmac.compare_digest(self.comprobacion, guardada)

    def guardar(self, obj: Any) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._secretos.encrypt(nonce, rellenar(_json(obj)), b"secretos")

    def leer(self, caja: bytes) -> Any:
        """ValueError si está dañada o no es de esta llave."""
        try:
            return json.loads(quitar_relleno(self._secretos.decrypt(caja[:12], caja[12:], b"secretos")))
        except InvalidTag:
            raise ValueError("no se puede leer lo guardado con esta llave") from None

    def ref(self, *partes: str) -> str:
        """Nombre estable y opaco de algo (un movimiento, una cuenta). Sin la llave no se puede adivinar."""
        return hmac.new(self._ids, _json(list(partes)), hashlib.sha256).hexdigest()[:32]

    def huella(self, obj: Any) -> str:
        return hmac.new(self._ids, b"huella" + _json(obj), hashlib.sha256).hexdigest()
