"""Leer los bancos y Swile y dejar los sobres listos. SOLO LECTURA: aquí nada mueve dinero.

Todo lo que el servidor necesita recordar (permisos, sesión de Swile, hasta qué día ha leído) es un
único objeto, `secretos`, que en disco va cifrado con la llave maestra. Mientras el iPhone no ha
abierto el servidor desde el último arranque, `maestra` es None y no se puede hacer nada.

Un movimiento asentado es un sobre para siempre. Los pendientes y el saldo van juntos en el sobre de
su cuenta, que se sustituye entero en cada lectura: así un pendiente que desaparece no deja rastro.
"""
from __future__ import annotations

import logging
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import banco_api, swile_api
from .almacen import Almacen
from .banco_api import BankError, Credencial
from .movimientos import ficha, limpio, poner_ids, saldos
from .sobre import Maestra, cerrar
from .swile_api import SwileError

log = logging.getLogger("hucha")

CADA = timedelta(hours=6)             # los bancos admiten unas 4 consultas al día sin el dueño delante
ESPERA_LIMITE = timedelta(hours=6)
ESPERA_FALLO = timedelta(hours=2)
HISTORIAL, REPASO, CORTO = 730, 10, 89        # días: primera lectura, solape de las siguientes, plan B
PAGINAS_SWILE = 60
NO_SE_PUEDE_LEER = {"ASPSP_ACCOUNT_NOT_ACCESSIBLE", "ACCOUNT_DOES_NOT_EXIST", "INVALID_ACCOUNT_ID"}
VACIO = {"credencial": None, "bancos": {}, "swile": None}


class Cerrado(Exception):
    """El iPhone todavía no ha abierto el servidor desde que arrancó."""


class Cambiado(Exception):
    """La conexión que se estaba leyendo ya no es la misma: lo leído se tira."""


def avanzar(antes: str | None, hechas: list[str], abiertas: list[str]) -> str | None:
    """Hasta qué día se da por leída una cuenta. Nunca en el futuro ni más allá del movimiento más
    antiguo sin cerrar: si no, al asentarse quedaría fuera de lo que se vuelve a mirar."""
    if not hechas:
        return antes
    hasta = max(hechas + ([antes] if antes else []))
    return min([hasta, ahora().date().isoformat(), *abiertas])


def ahora() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def leer_iso(texto: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Sincronizador:
    def __init__(self, almacen: Almacen):
        self.almacen = almacen
        self.maestra: Maestra | None = None
        self.trabajando = False
        self._datos = threading.RLock()       # para leer y cambiar `secretos`; nunca durante la red
        self._turno = threading.Lock()        # una sincronización a la vez
        self._renovar = threading.Lock()      # una renovación de Swile a la vez

    # ── abrir y secretos ──
    def abrir(self, maestra: Maestra) -> None:
        guardada = self.almacen.leer("comprobacion")
        if guardada is None or not maestra.coincide(guardada):
            raise ValueError("esa no es la llave de este servidor")
        self.maestra = maestra

    def llave(self) -> Maestra:
        if self.maestra is None:
            raise Cerrado
        return self.maestra

    def secretos(self, maestra: Maestra | None = None) -> dict:
        maestra, caja = maestra or self.llave(), self.almacen.leer("secretos")
        return {**VACIO, "bancos": {}} if caja is None else maestra.leer(caja)

    def cambiar(self, cambio: Callable[[dict], Any], maestra: Maestra | None = None) -> Any:
        """`maestra`: para acabar de guardar algo que ya no se puede perder aunque cierren entretanto."""
        maestra = maestra or self.llave()
        with self._datos:
            s = self.secretos(maestra)
            resultado = cambio(s)
            self.almacen.poner("secretos", maestra.guardar(s))
            return resultado

    def credencial(self) -> Credencial:
        c = self.secretos()["credencial"]
        if not c:
            raise BankError("NOT_CONFIGURED")
        return Credencial(c["app_id"], c["pem"].encode())

    # ── conexiones ──
    def guardar_permiso(self, nombre: str, pais: str, sesion: dict, exige: list[str]) -> str:
        """Guarda lo que devuelve el banco al dar permiso. Renovar un banco conserva hasta dónde se leyó."""
        ident = self.llave().ref("banco", nombre, pais)[:16]
        acceso = sesion.get("access") if isinstance(sesion.get("access"), dict) else {}
        cuentas = {}
        for c in sesion.get("accounts") or []:
            if not isinstance(c, dict) or not c.get("uid") or not c.get("identification_hash"):
                continue
            numero = c.get("account_id") if isinstance(c.get("account_id"), dict) else {}
            moneda = limpio(c.get("currency"), 3).upper()
            cuentas[self.llave().ref("cuenta", str(c["identification_hash"]), moneda)[:16]] = {
                "uid": str(c["uid"]), "nombre": limpio(c.get("name"), 80), "producto": limpio(c.get("product"), 80),
                "tipo": limpio(c.get("cash_account_type"), 8), "moneda": moneda,
                "fin": limpio(numero.get("iban"), 40).replace(" ", "")[-4:], "hasta": None}
        if not sesion.get("session_id") or not cuentas:
            raise BankError("NO_ACCOUNTS_ADDED")

        def cambio(s):
            antes = s["bancos"].get(ident, {}).get("cuentas", {})
            for clave, c in cuentas.items():
                c["hasta"] = antes.get(clave, {}).get("hasta")
            s["bancos"][ident] = {
                "banco": nombre, "pais": pais, "sesion": str(sesion["session_id"]), "cuentas": cuentas, "exige": exige,
                "vale_hasta": acceso.get("valid_until"), "estado": "conectado", "error": None, "ultima": None,
                "no_antes": None}
        self.cambiar(cambio)
        return ident

    def quitar_banco(self, ident: str) -> bool:
        banco = self.cambiar(lambda s: s["bancos"].pop(ident, None))
        if banco:
            try:
                banco_api.delete_session(self.credencial(), banco["sesion"])
            except BankError:
                pass                    # aquí ya no está; el permiso caduca solo en el banco
        return banco is not None

    def conectar_swile(self, renovacion: str) -> None:
        maestra = self.llave()
        nuevos = swile_api.refresh_grant(renovacion)
        # `hasta` vacío: puede ser otra cuenta. Se relee todo y lo ya guardado no se duplica.
        self.cambiar(lambda s: s.update(swile={
            **self._tokens(nuevos, renovacion), "sesion": secrets.token_hex(8), "estado": "conectado", "error": None,
            "ultima": None, "no_antes": None, "hasta": None}), maestra)

    # ── cuándo toca ──
    @staticmethod
    def _toca(c: dict, delante: bool) -> bool:
        if c["estado"] == "caducado":
            return False
        if delante:
            return True
        espera, ultima = leer_iso(c["no_antes"]), leer_iso(c["ultima"])
        return not (espera and espera > ahora()) and not (ultima and ahora() - ultima < CADA)

    def sincronizar(self, delante: Callable[[list[str]], dict | None] | None = None) -> bool:
        """Una pasada por todo lo que toque. `delante`: función que da las cabeceras Psu-* cuando el
        dueño lo ha pedido desde la app. False si ya había otra en marcha. Un banco que falla no
        impide leer los demás."""
        self.llave()
        if not self._turno.acquire(blocking=False):
            return False
        self.trabajando = True
        try:
            s = self.secretos()
            for ident, banco in s["bancos"].items():
                if self._toca(banco, delante is not None):
                    self._intentar(lambda: self._leer_banco(ident, banco, delante(banco["exige"]) if delante else None),
                                   lambda t: t["bancos"].get(ident), banco["sesion"])
            if s["swile"] and self._toca(s["swile"], delante is not None):
                self._intentar(lambda: self._leer_swile(s["swile"]), lambda t: t["swile"], s["swile"]["sesion"])
            return True
        finally:
            self.trabajando = False
            self._turno.release()

    def _intentar(self, leer: Callable[[], None], donde: Callable[[dict], dict | None], sesion: str) -> None:
        try:
            leer()
            return
        except (BankError, SwileError) as e:
            fin = e.session_gone
            limite, pasajero, codigo = e.rate_limited, e.transient, e.code
        except (Cerrado, Cambiado):
            return
        except Exception as e:                    # sin el texto del error: podría llevar datos del banco
            log.error("fallo inesperado al sincronizar: %s", type(e).__name__)
            fin, limite, pasajero, codigo = False, False, False, "INTERNO"

        def cambio(s):
            c = donde(s)
            if c is None or c["sesion"] != sesion:
                return
            c["error"] = codigo
            c["estado"] = "caducado" if fin else "conectado" if pasajero else "error"
            c["no_antes"] = iso(ahora() + (ESPERA_LIMITE if limite or not pasajero else ESPERA_FALLO))
        self.cambiar(cambio)

    # ── guardar sobres ──
    def _meter(self, tipo: str, obj: dict, ref: str) -> None:
        contenido = {"v": 1, "tipo": tipo, **obj}
        huella = self.llave().huella(contenido)
        if self.almacen.huella(ref) != huella:
            self.almacen.poner_caja(ref, huella, cerrar(self.almacen.leer("datos"), ref, contenido))

    # ── un banco ──
    def _movimientos(self, cred: Credencial, uid: str, hasta: str | None, psu: dict | None) -> tuple[list, bool]:
        hoy = ahora().date()
        if hasta is None:
            return banco_api.get_transactions(cred, uid, (hoy - timedelta(days=HISTORIAL)).isoformat(),
                                              strategy="longest", psu_headers=psu)
        desde = min(date.fromisoformat(hasta), hoy) - timedelta(days=REPASO)
        try:
            return banco_api.get_transactions(cred, uid, desde.isoformat(), hoy.isoformat(), "default", psu)
        except BankError as e:
            if e.code != "WRONG_TRANSACTIONS_PERIOD":
                raise
            return banco_api.get_transactions(cred, uid, (hoy - timedelta(days=CORTO)).isoformat(), hoy.isoformat(),
                                              "default", psu)

    def _leer_banco(self, ident: str, banco: dict, psu: dict | None) -> None:
        cred, leido, ultimo = self.credencial(), {}, None
        for clave, cuenta in banco["cuentas"].items():
            try:
                crudos_saldo = banco_api.get_balances(cred, cuenta["uid"], psu)
                crudos, completo = self._movimientos(cred, cuenta["uid"], cuenta["hasta"], psu)
            except BankError as e:
                if e.code not in NO_SE_PUEDE_LEER:
                    raise
                ultimo = e                        # esa cuenta no; las demás del banco, sí
                continue
            hechas, pendientes = [], []
            for crudo in crudos:
                f, pendiente = ficha(crudo)
                if f:
                    (pendientes if pendiente else hechas).append(f)
            poner_ids(hechas, clave, self.llave())
            poner_ids(pendientes, clave + "/pendiente", self.llave())
            leido[clave] = (saldos(crudos_saldo), hechas, pendientes, completo)
        if ultimo and not leido:
            raise ultimo

        momento = iso(ahora())
        with self._datos, self.almacen:           # los sobres y «hasta dónde he leído», juntos o nada
            s = self.secretos()
            actual = s["bancos"].get(ident)
            if actual is None or actual["sesion"] != banco["sesion"]:
                return                            # se desconectó o se renovó mientras se leía
            for clave, (saldo, hechas, pendientes, completo) in leido.items():
                c = actual["cuentas"][clave]
                for f in sorted(hechas, key=lambda f: f["fecha"]):
                    self._meter("movimiento", {"cuenta": clave, **f}, f["id"])
                self._meter("cuenta", {
                    "cuenta": clave, "conexion": ident, "banco": actual["banco"], "nombre": c["nombre"],
                    "producto": c["producto"], "clase": c["tipo"], "moneda": c["moneda"], "fin": c["fin"],
                    "saldos": saldo, "pendientes": pendientes, "completo": completo, "leido": momento},
                    self.llave().ref("estado", clave))
                if completo:                      # a medias no se avanza: la próxima vez se repite
                    c["hasta"] = avanzar(c["hasta"], [f["fecha"] for f in hechas], [f["fecha"] for f in pendientes])
            actual.update(estado="conectado", error=None, ultima=momento, no_antes=None)
            self.almacen.poner("secretos", self.llave().guardar(s))

    # ── Swile ──
    @staticmethod
    def _tokens(nuevos: dict, anterior: str) -> dict:
        return {"acceso": nuevos["access_token"], "renovacion": nuevos["refresh_token"] or anterior,
                "acceso_hasta": iso(ahora() + timedelta(seconds=nuevos["expires_in"]))}

    def _acceso_swile(self, sesion: str, forzar: bool = False) -> str:
        """Swile da un token de renovación distinto cada vez: se guarda antes de usar nada."""
        with self._renovar:
            maestra = self.llave()                # si cierran a mitad, el token nuevo se guarda igual
            sw = self.secretos(maestra)["swile"]
            if not sw or sw["sesion"] != sesion:
                raise Cambiado
            if not forzar and leer_iso(sw["acceso_hasta"]) - ahora() > timedelta(seconds=120):
                return sw["acceso"]
            tokens = self._tokens(swile_api.refresh_grant(sw["renovacion"]), sw["renovacion"])

            def cambio(s):
                # Si mientras tanto se ha desconectado o vuelto a conectar, no se pisa.
                if s["swile"] and s["swile"]["sesion"] == sesion:
                    s["swile"].update(tokens)
            self.cambiar(cambio, maestra)
            return tokens["acceso"]

    def _pedir_swile(self, sesion: str, leer: Callable, *args) -> Any:
        try:
            return leer(self._acceso_swile(sesion), *args)
        except SwileError as e:
            if e.code != "UNAUTHORIZED":
                raise
        return leer(self._acceso_swile(sesion, forzar=True), *args)

    def _leer_swile(self, sw: dict) -> None:
        hoy = ahora().date()
        suelo = hoy - timedelta(days=HISTORIAL)
        if sw["hasta"]:
            suelo = max(suelo, min(date.fromisoformat(sw["hasta"]), hoy) - timedelta(days=REPASO))
        cartera = self._pedir_swile(sw["sesion"], swile_api.get_wallets)
        filas, cursor, vistos, completo, dudosas = {}, "", set(), False, []
        for _ in range(PAGINAS_SWILE):
            items, siguiente, hay_mas = self._pedir_swile(sw["sesion"], swile_api.get_operations_page, cursor)
            dias = []
            for item in items:
                fila, motivo = swile_api.parse_operation(item)
                d = swile_api.parse_day(item.get("date")) if isinstance(item, dict) else None
                if d:
                    dias.append(d)
                    if motivo == "estado" and d >= suelo:       # Hucha no conoce ese estado: se volverá a mirar
                        dudosas.append(d.isoformat())
                if fila and date.fromisoformat(fila["date"]) >= suelo:
                    filas.setdefault(fila["id"], fila)
            if not items or not hay_mas or (dias and min(dias) < suelo):
                completo = True
                break
            if not siguiente or siguiente in vistos:
                break
            vistos.add(siguiente)
            cursor = siguiente
        swile_api.check_units(list(filas.values()))

        maestra, clave, momento = self.llave(), self.llave().ref("cuenta", "swile")[:16], iso(ahora())
        hechas, pendientes = [], []
        for f in filas.values():
            cent = -f["cents"] if f["debit"] else f["cents"]
            (pendientes if f["pending"] else hechas).append({
                "id": maestra.ref("movimiento", clave, f["id"]), "fecha": f["date"], "importe": f"{cent / 100:.2f}",
                "moneda": "EUR", "centimos": cent, "nombre": f["name"], "clase": f["kind"], "comida": f["food"],
                "con_tarjeta": f["card_cents"], "devuelto": f["refund_hint"], "codigo": f["code"]})
        with self._datos, self.almacen:
            s = self.secretos()
            if not s["swile"] or s["swile"]["sesion"] != sw["sesion"]:
                return
            for f in sorted(hechas, key=lambda f: f["fecha"]):
                self._meter("movimiento", {"cuenta": clave, **f}, f["id"])
            saldo = [] if cartera["cents"] is None else [{
                "tipo": "SWILE", "importe": f"{cartera['cents'] / 100:.2f}", "moneda": "EUR",
                "centimos": cartera["cents"], "fecha": None}]
            self._meter("cuenta", {
                "cuenta": clave, "conexion": "swile", "banco": "Swile", "nombre": cartera["label"], "producto": "",
                "clase": "COMIDA", "moneda": "EUR", "fin": "", "saldos": saldo, "pendientes": pendientes,
                "completo": completo, "leido": momento}, maestra.ref("estado", clave))
            if completo:
                s["swile"]["hasta"] = avanzar(sw["hasta"], [f["fecha"] for f in hechas],
                                              [f["fecha"] for f in pendientes] + dudosas)
            s["swile"].update(estado="conectado", error=None, ultima=momento, no_antes=None)
            self.almacen.poner("secretos", self.llave().guardar(s))


class Reloj:
    """El hilo que hace que todo esto ocurra solo, las 24 horas."""

    def __init__(self, sinc: Sincronizador, cada: float = 15 * 60):
        self.sinc, self.cada = sinc, cada
        self._aviso, self._fin = threading.Event(), False
        self._hilo = threading.Thread(target=self._vueltas, name="hucha-reloj", daemon=True)

    def arrancar(self) -> None:
        self._hilo.start()

    def ya(self) -> None:
        """Mira ahora mismo si toca algo (al abrir el servidor o conectar un banco)."""
        self._aviso.set()

    def parar(self) -> None:
        self._fin = True
        self._aviso.set()

    def _vueltas(self) -> None:
        while not self._fin:
            self._aviso.wait(self.cada)
            self._aviso.clear()
            if self._fin:
                return
            try:
                self.sinc.sincronizar()
            except Cerrado:
                pass
            except Exception as e:
                log.error("fallo inesperado en el reloj: %s", type(e).__name__)
