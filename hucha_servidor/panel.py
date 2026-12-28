"""Quién puede entrar en el panel de control del Umbrel: contraseña Y passkey, las dos.

Decisión del dueño (28 dic 2026): el panel lleva solo cosas del servidor. No es la app: aquí no se ven
saldos, movimientos ni nombres de cuentas (y los movimientos el servidor no los puede abrir).

* La passkey se comprueba primero. Sin ella no se llega ni a mirar la contraseña, así que nadie puede
  ponerse a probar contraseñas. De la contraseña solo se guarda su scrypt.
* La sesión es un número al azar que vive en la memoria del servidor y en la pestaña del navegador. NO es
  una cookie a propósito: las cookies no distinguen puertos, y las demás apps del Umbrel están en la
  misma dirección. Por lo mismo, la passkey solo vale para la dirección entera, con su puerto.
* Lo delicado (quitar un banco, un código para otro iPhone…) vuelve a pedir la passkey si hace más de 5
  minutos de la última vez.

La primera vez pide un código que solo se ve en el Umbrel. Si se pierde la contraseña o la passkey:
`python -m hucha_servidor panel` borra las dos y da un código nuevo. No toca ningún dato.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from webauthn import verify_authentication_response, verify_registration_response

from .acceso import ALFABETO, Rechazo
from .almacen import Almacen

INACTIVA, MAXIMA = 15 * 60, 8 * 3600       # segundos sin tocar nada, y en total
CONFIRMADA = 5 * 60
RETO = 5 * 60                              # lo que vale un reto
FALLOS, CASTIGO = 5, 5 * 60
CLAVE_MIN, CLAVE_MAX = 10, 200
LLAVES = 10


def b64url(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode()


def huella_codigo(codigo: str) -> bytes:
    return hashlib.sha256(re.sub(r"[^A-Z0-9]", "", codigo.upper()).encode()).digest()


def _scrypt(clave: str, sal: bytes) -> bytes:
    return hashlib.scrypt(clave.encode("utf-8", "replace"), salt=sal, n=2 ** 15, r=8, p=3, maxmem=80 * 1024 * 1024,
                          dklen=32)


@dataclass
class Sesion:
    empieza: float
    vista: float
    confirmada: float
    generacion: bytes          # con qué contraseña se entró: si cambia o se borra, la sesión ya no vale
    llave: str
    huella: bytes = field(repr=False, default=b"")


class Panel:
    def __init__(self, almacen: Almacen, codigo: str = "", reloj=time.time):
        if codigo and len(re.sub(r"[^A-Za-z0-9]", "", codigo)) < 16:
            raise ValueError("HUCHA_CODIGO_PANEL tiene que llevar al menos 16 letras o números")
        self.almacen, self.reloj = almacen, reloj
        self._codigo = huella_codigo(codigo) if codigo else None
        self._sesiones: dict[bytes, Sesion] = {}
        self._sello = secrets.token_bytes(32)      # con qué se sellan los retos; cambia en cada arranque
        self._gastados: dict[bytes, float] = {}
        self._anotado = 0.0
        self._fallos, self._hasta = 0, 0.0
        self._candado = threading.RLock()

    # ── crearlo ──
    @property
    def configurado(self) -> bool:
        return self.almacen.leer("panel_clave") is not None

    @property
    def sitio(self) -> str | None:
        """La dirección con la que se creó. La passkey no vale en ninguna otra."""
        s = self.almacen.leer("panel_sitio")
        return s.decode() if s else None

    def codigo_nuevo(self) -> str:
        codigo = "".join(secrets.choice(ALFABETO) for _ in range(20))
        self.almacen.poner("panel_codigo", huella_codigo(codigo))
        return "-".join(codigo[i:i + 5] for i in range(0, 20, 5))

    @property
    def con_codigo_de_umbrel(self) -> bool:
        return self._codigo is not None and self.almacen.leer("panel_codigo") is None

    def borrar(self) -> str:
        """Empezar de cero con el panel. Los datos, los bancos y el iPhone se quedan como están."""
        with self.almacen as a:
            for k in ("panel_clave", "panel_sitio", "panel_usuario"):
                a.poner(k, None)
            a.vaciar_llaves()
            codigo = self.codigo_nuevo()
        self.almacen.suceso("panel_borrado")
        return codigo

    def comprobar_codigo(self, codigo: str) -> None:
        if self.configurado:
            raise Rechazo("YA_HAY_PANEL", 409)
        bueno = self.almacen.leer("panel_codigo") or self._codigo
        if bueno is None or not hmac.compare_digest(huella_codigo(codigo), bueno):
            raise Rechazo("CODIGO", 403)

    def crear(self, codigo: str, clave: str, sitio: str, credencial: dict, nombre: str) -> str:
        self.comprobar_codigo(codigo)
        self._clave_buena(clave)
        if hmac.compare_digest(huella_codigo(clave), huella_codigo(codigo)):
            raise Rechazo("CLAVE_CODIGO", 422)
        llave = self._registrar(credencial, sitio)
        caja = self._cerrar_clave(clave)
        with self.almacen as a:
            self.comprobar_codigo(codigo)          # dentro: no pueden crearlo dos a la vez
            a.poner("panel_clave", caja)
            a.poner("panel_sitio", sitio.encode())
            a.poner("panel_codigo", None)
            a.poner_llave(*llave, nombre, int(self.reloj()))
        self.almacen.suceso("panel_creado")
        return self._sesion(llave[0], caja)

    # ── la contraseña ──
    @staticmethod
    def _clave_buena(clave: str) -> None:
        if not CLAVE_MIN <= len(clave) <= CLAVE_MAX or len(set(clave)) < 5:
            raise Rechazo("CLAVE_CORTA", 422)

    @staticmethod
    def _cerrar_clave(clave: str) -> bytes:
        sal = secrets.token_bytes(16)
        return sal + _scrypt(clave, sal)

    def _comprobar_clave(self, clave: str) -> bytes:
        """Aquí solo llega quien ya ha enseñado la passkey. A los 5 fallos seguidos, a esperar.
        Devuelve lo que ha comprobado: si cambia mientras tanto, la sesión que salga de aquí no vale."""
        with self._candado:
            if self.reloj() < self._hasta:
                raise Rechazo("ESPERA", 429)
            caja = self.almacen.leer("panel_clave")
            bien = caja is not None and len(clave) <= CLAVE_MAX and \
                hmac.compare_digest(_scrypt(clave, caja[:16]), caja[16:])
            self._fallos = 0 if bien else self._fallos + 1
            if self._fallos >= FALLOS:
                self._fallos, self._hasta = 0, self.reloj() + CASTIGO
        if not bien:
            self.almacen.suceso("entrada_fallida")
            raise Rechazo("CLAVE", 401)
        return caja

    def cambiar_clave(self, s: Sesion, antes: str, nueva: str) -> str:
        """Cierra todas las sesiones; devuelve una para esta pestaña, sin alargar nada: no se ha usado la passkey."""
        vieja = self._comprobar_clave(antes)
        self._clave_buena(nueva)
        caja = self._cerrar_clave(nueva)
        with self.almacen as a:
            if a.leer("panel_clave") != vieja:     # la han cambiado o han borrado el panel mientras tanto
                raise Rechazo("SESION")
            a.poner("panel_clave", caja)
        self.almacen.suceso("clave_cambiada")
        self.salir_todas()
        return self._sesion(s.llave, caja, s)

    # ── la passkey ──
    def _reto(self, para: str) -> str:
        """Azar + hasta cuándo vale + sello. No se apunta en ningún sitio: si se guardaran, cualquiera de casa
        podría pedir miles y echar el del dueño mientras pone la cara."""
        datos = secrets.token_bytes(16) + int(self.reloj() + RETO).to_bytes(8, "big")
        return b64url(datos + self._sellar(para, datos))

    def _sellar(self, para: str, datos: bytes) -> bytes:
        return hmac.digest(self._sello, para.encode() + b"\0" + datos, "sha256")

    def _leer_reto(self, credencial: dict, para: str) -> bytes:
        """El reto que dice haber firmado, si es uno de los nuestros, para esto y a tiempo."""
        try:
            cliente = json.loads(base64.urlsafe_b64decode(credencial["response"]["clientDataJSON"] + "=="))
            reto = base64.urlsafe_b64decode(cliente["challenge"] + "==")
        except (KeyError, TypeError, ValueError, RecursionError):
            raise Rechazo("PASSKEY") from None
        if len(reto) != 56 or not hmac.compare_digest(self._sellar(para, reto[:24]), reto[24:]) \
                or int.from_bytes(reto[16:24], "big") < self.reloj():
            raise Rechazo("PASSKEY")
        return reto

    def _gastar(self, reto: bytes) -> None:
        """Cada reto vale una vez. Solo se apunta cuando la firma ya es buena."""
        with self._candado:
            ahora = self.reloj()
            self._gastados = {k: v for k, v in self._gastados.items() if v >= ahora}
            if reto in self._gastados:
                raise Rechazo("PASSKEY")
            self._gastados[reto] = int.from_bytes(reto[16:24], "big")

    def _usuario(self) -> bytes:
        with self.almacen as a:
            u = a.leer("panel_usuario")
            if u is None:
                u = secrets.token_bytes(32)
                a.poner("panel_usuario", u)
        return u

    def opciones_crear(self, sitio: str) -> dict:
        nombre = "Panel de Hucha"
        return {"challenge": self._reto("crear"), "rp": {"id": sin_puerto(sitio), "name": "Hucha"},
                "user": {"id": b64url(self._usuario()), "name": nombre, "displayName": nombre},
                "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in (-7, -257)],
                "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True,
                                           "userVerification": "required"},
                "excludeCredentials": [{"type": "public-key", "id": x["id"]} for x in self.almacen.llaves()],
                "attestation": "none", "timeout": RETO * 1000}

    def opciones_entrar(self, para: str = "entrar") -> dict:
        """Sin lista de passkeys: a quien no ha entrado no se le dice cuáles hay."""
        return {"challenge": self._reto(para), "rpId": sin_puerto(self.sitio or ""), "userVerification": "required",
                "timeout": RETO * 1000}

    def _registrar(self, credencial: dict, sitio: str) -> tuple[str, bytes, int]:
        reto = self._leer_reto(credencial, "crear")
        try:
            v = verify_registration_response(credential=credencial, expected_challenge=reto, require_user_verification=True,
                                             expected_rp_id=sin_puerto(sitio), expected_origin=f"https://{sitio}")
        except Exception:      # lo que mande el navegador puede venir roto de mil maneras
            raise Rechazo("PASSKEY") from None
        self._gastar(reto)
        return b64url(v.credential_id), v.credential_public_key, v.sign_count

    def _comprobar_passkey(self, credencial: dict, para: str) -> str:
        reto, sitio = self._leer_reto(credencial, para), self.sitio or ""
        ident = credencial.get("id")
        llave = next((x for x in self.almacen.llaves() if x["id"] == ident), None)
        if llave is None:
            raise Rechazo("PASSKEY")
        try:
            v = verify_authentication_response(
                credential=credencial, expected_challenge=reto, expected_rp_id=sin_puerto(sitio),
                expected_origin=f"https://{sitio}", credential_public_key=llave["publica"],
                credential_current_sign_count=llave["cuenta"], require_user_verification=True)
        except Exception:      # lo que mande el navegador puede venir roto de mil maneras
            raise Rechazo("PASSKEY") from None
        self._gastar(reto)
        self.almacen.usar_llave(ident, v.new_sign_count, int(self.reloj()))
        return ident

    def anadir_llave(self, s: Sesion, credencial: dict, nombre: str) -> None:
        llave = self._registrar(credencial, self.sitio or "")
        with self.almacen as a:
            hay = a.llaves()
            if a.leer("panel_clave") != s.generacion:       # han borrado el panel mientras tanto
                raise Rechazo("SESION")
            if len(hay) >= LLAVES:
                raise Rechazo("DEMASIADAS", 409)
            if any(x["id"] == llave[0] for x in hay):
                raise Rechazo("PASSKEY", 409)
            a.poner_llave(*llave, nombre, int(self.reloj()))
        self.almacen.suceso("llave_nueva")

    def quitar_llave(self, ident: str) -> None:
        with self.almacen as a:
            l = a.llaves()
            if not any(x["id"] == ident for x in l):
                raise Rechazo("NO_HAY", 404)
            if len(l) == 1:
                raise Rechazo("ULTIMA_LLAVE", 409)
            a.quitar_llave(ident)
        with self._candado:                        # quien entró con ella, fuera
            self._sesiones = {k: s for k, s in self._sesiones.items() if s.llave != ident}
        self.almacen.suceso("llave_quitada")

    # ── entrar y seguir dentro ──
    def entrar(self, clave: str, credencial: dict) -> str:
        try:
            ident = self._comprobar_passkey(credencial, "entrar")
        except Rechazo:
            with self._candado:                    # como mucho una vez por minuto: esto lo puede provocar cualquiera
                toca = self.reloj() - self._anotado > 60
                if toca:
                    self._anotado = self.reloj()
            if toca:
                self.almacen.suceso("sin_passkey")
            raise
        caja = self._comprobar_clave(clave)
        self.almacen.suceso("entrada")
        return self._sesion(ident, caja)

    def _sesion(self, llave: str, clave: bytes, antes: Sesion | None = None) -> str:
        token, ahora = secrets.token_urlsafe(32), self.reloj()
        h = hashlib.sha256(token.encode()).digest()
        with self._candado:
            self._sesiones = {k: s for k, s in self._sesiones.items() if self._viva(s)}
            self._sesiones[h] = Sesion(antes.empieza if antes else ahora, ahora, antes.confirmada if antes else ahora,
                                       clave, llave, h)
        return token

    def _viva(self, s: Sesion) -> bool:
        ahora = self.reloj()
        return ahora - s.vista <= INACTIVA and ahora - s.empieza <= MAXIMA

    def sesion(self, cabeceras) -> Sesion:
        """`x-hucha-sola`: la página mirando por su cuenta. Eso no cuenta como estar usándola."""
        tipo, _, token = cabeceras.get("authorization", "").partition(" ")
        with self._candado:
            s = self._sesiones.get(hashlib.sha256(token.encode()).digest()) if tipo == "Bearer" else None
            if s is None or not self._viva(s) or self.almacen.leer("panel_clave") != s.generacion \
                    or not any(x["id"] == s.llave for x in self.almacen.llaves()):
                raise Rechazo("SESION")
            if not cabeceras.get("x-hucha-sola"):
                s.vista = self.reloj()
            return s

    def exigir_confirmada(self, s: Sesion) -> None:
        if self.reloj() - s.confirmada > CONFIRMADA:
            raise Rechazo("CONFIRMA", 403)

    def confirmar(self, s: Sesion, credencial: dict) -> None:
        self._comprobar_passkey(credencial, "confirmar")
        s.confirmada = self.reloj()

    def salir(self, s: Sesion) -> None:
        with self._candado:
            self._sesiones.pop(s.huella, None)

    def salir_todas(self) -> None:
        with self._candado:
            self._sesiones.clear()

    @property
    def abiertas(self) -> int:
        with self._candado:
            return sum(self._viva(s) for s in self._sesiones.values())


def sin_puerto(sitio: str) -> str:
    return re.sub(r":\d{1,5}$", "", sitio)
