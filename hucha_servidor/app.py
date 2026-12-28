"""Las puertas del servidor. El contrato para la app está en CONTRATO.md.

/v1 es del iPhone: todo va firmado por el emparejado menos /v1/recuperar y /v1/emparejar, que piden un
código sacado en el panel. /panel es el panel de control del Umbrel (panel.py): contraseña y passkey.
Abiertas solo quedan /salud (no dice nada), /banco/vuelta (solo acepta la referencia de un permiso que se
acaba de pedir) y la página del panel, que sin entrar no enseña nada. La app no se sirve desde aquí.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import VERSION, banco_api
from .acceso import Acceso, Rechazo
from .almacen import Almacen, Conflicto
from .banco_api import BankError, Credencial
from .panel import CLAVE_MAX, Panel, Sesion
from .sincronizar import Cerrado, Reloj, Sincronizador, ahora
from .sobre import Maestra
from .swile_api import SwileError

log = logging.getLogger("hucha")
for _nombre in ("httpx", "httpcore"):       # apuntan las direcciones completas, con los ids de las cuentas
    logging.getLogger(_nombre).setLevel(logging.WARNING)
CUERPO, CUERPO_COPIA = 64 * 1024, 16 * 1024 * 1024
LLEGAR, LLEGAR_COPIA = 20, 300             # segundos para que llegue entero lo que mandan
RECUPERACION = 4096
PERMISO = 30 * 60                       # lo que se espera a que vuelva del banco
CABECERAS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}
# La página del panel: solo lo suyo, nada de fuera y nada escrito dentro del HTML. Sin HSTS a propósito: valdría
# para todos los puertos de esa dirección y dejaría sin abrir otras apps del Umbrel.
CABECERAS_PANEL = {**CABECERAS, "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
                   "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
                                              "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                                              "frame-ancestors 'none'"}
WEB = Path(__file__).parent / "web"
TIPOS = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png"}


@dataclass
class Peticion:
    cuerpo: bytes
    consulta: dict[str, str]
    cabeceras: Any
    ip: str
    ruta: dict[str, str]
    sesion: Sesion | None = None          # la del panel, si viene de ahí

    @property
    def anfitrion(self) -> str:
        return anfitrion(self.cabeceras)

    def json(self) -> dict:
        try:
            datos = json.loads(self.cuerpo)
        except (ValueError, RecursionError):
            datos = None
        if not isinstance(datos, dict):
            raise Rechazo("DATOS", 422)
        return datos

    def texto(self, nombre: str, largo: int = 200) -> str:
        valor = self.json().get(nombre)
        if not isinstance(valor, str) or not valor.strip() or len(valor) > largo:
            raise Rechazo("DATOS", 422)
        return valor.strip()

    def binario(self, nombre: str, largo: int) -> bytes:
        try:
            return base64.b64decode(self.texto(nombre, largo * 2), validate=True)[:largo + 1]
        except ValueError:
            raise Rechazo("DATOS", 422) from None

    def credencial(self) -> dict:
        """Lo que ha contestado la passkey."""
        valor = self.json().get("credencial")
        if not isinstance(valor, dict):
            raise Rechazo("DATOS", 422)
        return valor

    def clave(self, nombre: str) -> str:
        """Una contraseña va tal cual: ni se recorta ni se le quitan espacios."""
        valor = self.json().get(nombre)
        if not isinstance(valor, str) or not valor or len(valor) > CLAVE_MAX:
            raise Rechazo("DATOS", 422)
        return valor

    def numero(self, nombre: str, defecto: int, tope: int) -> int:
        valor = self.consulta.get(nombre, str(defecto))
        if not re.fullmatch(r"[0-9]{1,15}", valor):
            raise Rechazo("DATOS", 422)
        return min(int(valor), tope)


def anfitrion(cabeceras) -> str:
    """La dirección que escribió el iPhone; el proxy del Umbrel puede cambiar Host al pasar."""
    return (cabeceras.get("x-forwarded-host") or cabeceras.get("host", "")).split(",")[0].strip().lower()


def b64(datos: bytes) -> str:
    return base64.b64encode(datos).decode()


class Servidor:
    """Un servidor es una carpeta: una persona, un iPhone, unas llaves y un panel."""

    def __init__(self, carpeta: Path, anfitriones: tuple[str, ...] = ("*.ts.net",), solo: bool = True, codigo_panel: str = "",
                 nombre: str = ""):
        """nombre: cómo se llama este servidor en Tailscale. Con él solo vale https://<nombre>.<red>.ts.net."""
        if nombre and not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?", nombre):
            raise ValueError("HUCHA_NOMBRE solo lleva minúsculas, números y guiones")
        self.almacen = Almacen(carpeta / "hucha.db")
        self.acceso = Acceso(self.almacen)
        self.panel = Panel(self.almacen, codigo_panel)
        self.arranque, self.iphone_visto = int(time.time()), 0
        self.sinc = Sincronizador(self.almacen)
        self.reloj = Reloj(self.sinc)
        self.anfitriones, self.solo, self.nombre = anfitriones, solo, nombre
        self._permisos: dict[str, dict] = {}         # solo en memoria: permisos pedidos y sin volver
        self._candado = threading.Lock()

    # ── emparejar y abrir ──
    def recuperar(self, p: Peticion) -> dict:
        self.acceso.comprobar_codigo(p.texto("codigo"))
        caja = self.almacen.leer("recuperacion")
        if caja is None:
            raise Rechazo("NADA_QUE_RECUPERAR", 404)
        return {"recuperacion": b64(caja), "datos": b64(self.almacen.leer("datos"))}

    def emparejar(self, p: Peticion) -> dict:
        firma, datos = p.binario("firma", 65), p.binario("datos", 65)
        recuperacion = p.binario("recuperacion", RECUPERACION)
        if len(recuperacion) > RECUPERACION:
            raise Rechazo("DATOS", 422)
        self.acceso.comprobar_codigo(p.texto("codigo"))
        # Firmada con la misma llave que trae: demuestra que la tiene.
        self.acceso.comprobar_firma(firma, "POST", "/v1/emparejar", p.cabeceras, p.cuerpo)
        maestra = Maestra(p.binario("maestra", 32))
        self.acceso.emparejar(p.texto("codigo"), firma, datos, maestra, recuperacion)
        self.sinc.abrir(maestra)
        self.reloj.ya()
        self.iphone_visto = int(time.time())
        self.almacen.suceso("emparejado")
        return self.estado(p)

    def abrir(self, p: Peticion) -> dict:
        try:
            self.sinc.abrir(Maestra(p.binario("maestra", 32)))
        except ValueError:
            raise Rechazo("OTRAS_LLAVES", 409) from None
        self.almacen.suceso("abierto")
        self.reloj.ya()
        return self.estado(p)

    def cerrar(self, p: Peticion) -> dict:
        self.sinc.maestra = None
        self.almacen.suceso("cerrado")
        return self.estado(p)

    def estado(self, p: Peticion) -> dict:
        salida = {"version": VERSION, "abierto": self.sinc.maestra is not None, "sincronizando": self.sinc.trabajando,
                  "orden": self.almacen.ultimo_orden(), "copia": self.almacen.version_copia(),
                  "hora": int(time.time())}
        if salida["abierto"]:
            s = self.sinc.secretos()
            salida["credencial"] = s["credencial"] is not None
            salida["bancos"] = [{"id": i, **{k: b[k] for k in ("banco", "pais", "estado", "error", "ultima",
                                                              "vale_hasta")}} for i, b in s["bancos"].items()]
            salida["swile"] = s["swile"] and {k: s["swile"][k] for k in ("estado", "error", "ultima")}
        return salida

    # ── los sobres y la copia ──
    def cajas(self, p: Peticion) -> dict:
        filas = self.almacen.cajas(p.numero("desde", 0, 10 ** 15), max(1, p.numero("limite", 500, 1000)))
        return {"cajas": [{"orden": o, "ref": r, "sobre": b64(s)} for o, r, s in filas],
                "orden": filas[-1][0] if filas else p.numero("desde", 0, 10 ** 15)}

    def leer_copia(self, p: Peticion) -> Response:
        fila = self.almacen.copia(p.numero("version", 0, 10 ** 15) or None)
        if fila is None:
            raise Rechazo("NO_HAY", 404)
        return Response(fila[1], media_type="application/octet-stream", headers={"X-Hucha-Version": str(fila[0])})

    def poner_copia(self, p: Peticion) -> dict:
        if not p.cuerpo:
            raise Rechazo("DATOS", 422)
        try:
            return {"version": self.almacen.poner_copia(p.numero("anterior", 0, 10 ** 15), p.cuerpo)}
        except Conflicto:
            raise Rechazo("COPIA_VIEJA", 409) from None

    # ── bancos ──
    def sincronizar(self, p: Peticion) -> dict:
        self.sinc.llave()

        def delante(exige: list[str]) -> dict | None:
            """Cabeceras Psu-*: TODAS las que exige el banco o ninguna."""
            hay = {"psu-ip-address": p.ip, "psu-user-agent": p.cabeceras.get("user-agent", ""),
                   "psu-accept": p.cabeceras.get("accept", ""), "psu-accept-charset": "utf-8",
                   "psu-accept-encoding": p.cabeceras.get("accept-encoding", ""),
                   "psu-accept-language": p.cabeceras.get("accept-language", "")}
            nombres = {n.strip().lower() for n in exige}
            if any(not hay.get(n) for n in nombres):
                return None
            return {n.title(): hay[n] for n in nombres | {"psu-ip-address", "psu-user-agent"} if hay[n]} or None

        if not self.sinc.trabajando:
            threading.Thread(target=self._pasada, args=(delante,), daemon=True).start()
        return {"en_marcha": True}

    def _pasada(self, delante: Callable) -> None:
        try:
            self.sinc.sincronizar(delante)
        except Cerrado:
            pass

    def credencial(self, p: Peticion) -> dict:
        app_id, pem = p.texto("app_id", 60), p.texto("pem", 20_000)
        if not banco_api.valid_app_id(app_id):
            raise Rechazo("DATOS", 422)
        try:
            pem = banco_api.validate_pem(pem.encode()).decode()
        except ValueError:
            raise Rechazo("CLAVE_BANCO", 422) from None
        datos = banco_api.get_application(Credencial(app_id, pem.encode()))
        self.sinc.cambiar(lambda s: s.update(credencial={"app_id": app_id, "pem": pem}))
        self.almacen.suceso("credencial")
        vuelta = f"https://{p.anfitrion}/banco/vuelta"
        return {"activa": bool(datos.get("active")), "vuelta": vuelta,
                "vuelta_registrada": vuelta in (datos.get("redirect_urls") or [])}

    def lista_bancos(self, p: Peticion) -> dict:
        return {"bancos": [{"nombre": b["name"], "pais": b.get("country"), "logo": b.get("logo")}
                           for b in banco_api.get_aspsps(self.sinc.credencial(), p.consulta.get("pais", "FR"))]}

    def conectar(self, p: Peticion) -> dict:
        nombre, pais, cred = p.texto("banco"), p.texto("pais", 2).upper(), self.sinc.credencial()
        banco = next((b for b in banco_api.get_aspsps(cred, pais) if b["name"] == nombre), None)
        if banco is None:
            raise Rechazo("BANCO", 422)
        estado = secrets.token_urlsafe(32)
        datos = banco_api.start_auth(cred, nombre, pais, estado, f"https://{p.anfitrion}/banco/vuelta",
                                     banco_api.consent_valid_until(banco.get("maximum_consent_validity"), ahora()))
        exige = banco.get("required_psu_headers")
        with self._candado:
            limite = time.monotonic()
            self._permisos = {k: v for k, v in self._permisos.items() if v["hasta"] > limite}
            self._permisos[estado] = {"hasta": limite + PERMISO, "banco": nombre, "pais": pais, "panel": p.sesion is not None,
                                      "exige": [str(h) for h in exige] if isinstance(exige, list) else []}
        return {"url": datos["url"]}

    def quitar(self, p: Peticion) -> dict:
        if not self.sinc.quitar_banco(p.ruta["id"]):
            raise Rechazo("NO_HAY", 404)
        self.almacen.suceso("banco_quitado")
        return self.estado(p)

    def vuelta(self, p: Peticion) -> HTMLResponse:
        """Aquí manda el banco al navegador. La página no enseña nada que venga en la dirección."""
        with self._candado:
            permiso = self._permisos.pop(p.consulta.get("state", ""), None)
        codigo = p.consulta.get("code", "")
        if permiso is None or permiso["hasta"] < time.monotonic():
            return pagina("Este enlace ya no vale", "Vuelve a Hucha y empieza la conexión otra vez.", 400)
        panel = permiso["panel"]
        if not codigo or len(codigo) > 4000:
            return pagina("No se ha conectado", "El banco no ha dado el permiso.", 400, panel)
        try:
            sesion = banco_api.create_session(self.sinc.credencial(), codigo)
            self.sinc.guardar_permiso(permiso["banco"], permiso["pais"], sesion, permiso["exige"])
        except (BankError, Cerrado):
            return pagina("No se ha conectado", "Algo ha fallado al hablar con el banco. Prueba otra vez.", 400, panel)
        self.almacen.suceso("banco_conectado")
        self.reloj.ya()
        return pagina("Banco conectado", "Sus movimientos empiezan a llegar solos." if panel else "Ya puedes volver a Hucha.",
                      200, panel)

    # ── Swile ──
    def swile(self, p: Peticion) -> dict:
        self.sinc.llave()
        self.sinc.conectar_swile(p.texto("renovacion", 400))
        self.almacen.suceso("swile_conectado")
        self.reloj.ya()
        return self.estado(p)

    def quitar_swile(self, p: Peticion) -> dict:
        self.sinc.cambiar(lambda s: s.update(swile=None))
        self.almacen.suceso("swile_quitado")
        return self.estado(p)

    # ── el panel de control ──
    def _aqui(self, p: Peticion) -> None:
        """La passkey está atada a una dirección: en otra no se puede ni crear ni usar."""
        if self.panel.sitio and p.anfitrion != self.panel.sitio:
            raise Rechazo("OTRA_DIRECCION", 421)

    def panel_inicio(self, p: Peticion) -> dict:
        return {"configurado": self.panel.configurado, "sitio": self.panel.sitio, "aqui": p.anfitrion,
                "umbrel": self.panel.con_codigo_de_umbrel}

    def panel_empezar(self, p: Peticion) -> dict:
        self.panel.comprobar_codigo(p.texto("codigo"))
        return self.panel.opciones_crear(p.anfitrion)

    def panel_crear(self, p: Peticion) -> dict:
        return {"sesion": self.panel.crear(p.texto("codigo"), p.clave("clave"), p.anfitrion, p.credencial(),
                                           p.texto("nombre", 40))}

    def panel_reto(self, p: Peticion) -> dict:
        self._aqui(p)
        if not self.panel.configurado:
            raise Rechazo("SIN_PANEL", 409)
        return self.panel.opciones_entrar()

    def panel_entrar(self, p: Peticion) -> dict:
        self._aqui(p)
        return {"sesion": self.panel.entrar(p.clave("clave"), p.credencial())}

    def panel_estado(self, p: Peticion) -> dict:
        """Cómo está el servidor. Ni saldos, ni movimientos, ni nombres o números de cuentas."""
        ruta = self.almacen.ruta
        salida = {
            "version": VERSION, "hora": int(time.time()), "arranque": self.arranque,
            "abierto": self.sinc.maestra is not None, "sincronizando": self.sinc.trabajando,
            "direccion": p.anfitrion, "vuelta": f"https://{p.anfitrion}/banco/vuelta",
            "iphone": {"emparejado": self.acceso.emparejado, "visto": self.iphone_visto or None,
                       "habia": self.almacen.leer("comprobacion") is not None},
            "guardado": {"sobres": self.almacen.cuantas_cajas(), "copias": self.almacen.copias(),
                         "ocupa": ruta.stat().st_size, "libre": shutil.disk_usage(ruta.parent).free},
            "seguridad": {"llaves": [{k: x[k] for k in ("id", "nombre", "creada", "usada")} | {"esta": x["id"] == p.sesion.llave}
                                     for x in self.almacen.llaves()], "sesiones": self.panel.abiertas},
            "sucesos": self.almacen.sucesos()}
        if salida["abierto"]:
            s = self.sinc.secretos()

            def conexion(c: dict, error) -> dict:
                return {"estado": c["estado"], "error": c["error"] and {"codigo": c["error"], "texto": error(c["error"])},
                        "ultima": c["ultima"]}
            salida["credencial"] = s["credencial"] is not None
            salida["bancos"] = [{"id": i, "banco": b["banco"], "pais": b["pais"], "cuentas": len(b["cuentas"]),
                                 "vale_hasta": b["vale_hasta"], **conexion(b, banco_api.spanish_message)}
                                for i, b in s["bancos"].items()]
            salida["swile"] = s["swile"] and conexion(s["swile"], lambda c: SwileError(c).message)
        return salida

    def panel_salir(self, p: Peticion) -> dict:
        self.panel.salir(p.sesion)
        return {}

    def panel_salir_todas(self, p: Peticion) -> dict:
        self.panel.salir_todas()
        self.almacen.suceso("sesiones_cerradas")
        return {}

    def panel_reto_confirmar(self, p: Peticion) -> dict:
        return self.panel.opciones_entrar("confirmar")

    def panel_confirmar(self, p: Peticion) -> dict:
        self.panel.confirmar(p.sesion, p.credencial())
        return {}

    def panel_cerrar(self, p: Peticion) -> dict:
        self.cerrar(p)
        return self.panel_estado(p)

    def panel_codigo_iphone(self, p: Peticion) -> dict:
        codigo = self.acceso.codigo_nuevo()
        self.almacen.suceso("codigo_iphone")
        return {"codigo": codigo, "direccion": p.anfitrion, "habia": self.almacen.leer("comprobacion") is not None}

    def panel_desvincular(self, p: Peticion) -> dict:
        self.acceso.desvincular()
        self.sinc.maestra = None
        self.iphone_visto = 0
        self.almacen.suceso("desvinculado")
        return self.panel_estado(p)

    def panel_quitar_banco(self, p: Peticion) -> dict:
        self.quitar(p)
        return self.panel_estado(p)

    def panel_quitar_swile(self, p: Peticion) -> dict:
        self.quitar_swile(p)
        return self.panel_estado(p)

    def panel_reto_llave(self, p: Peticion) -> dict:
        return self.panel.opciones_crear(self.panel.sitio)

    def panel_llave(self, p: Peticion) -> dict:
        self.panel.anadir_llave(p.sesion, p.credencial(), p.texto("nombre", 40))
        return self.panel_estado(p)

    def panel_quitar_llave(self, p: Peticion) -> dict:
        if p.ruta["id"] == p.sesion.llave:
            raise Rechazo("LLAVE_EN_USO", 409)
        self.panel.quitar_llave(p.ruta["id"])
        return self.panel_estado(p)

    def panel_clave(self, p: Peticion) -> dict:
        return {"sesion": self.panel.cambiar_clave(p.sesion, p.clave("antes"), p.clave("nueva"))}

    # ── la aplicación web ──
    def _anfitrion_bueno(self, host: str) -> bool:
        nombre = re.sub(r":\d{1,5}$", "", host.lower())
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", nombre):
            return False
        # Tailscale añade un número («hucha-1») si el nombre ya estaba cogido.
        if self.nombre and not re.fullmatch(re.escape(self.nombre) + r"(-\d+)?(\.[a-z0-9-]+){3}", host.lower()):
            return False
        return any(nombre.endswith(a[1:]) if a.startswith("*.") else nombre == a for a in self.anfitriones)

    def _buena(self, host: str) -> str | None:
        """La dirección buena, para quien llega por otra (el icono de Umbrel abre la del Umbrel con su puerto)."""
        if self.panel.sitio and self._anfitrion_bueno(self.panel.sitio):
            return self.panel.sitio
        red = re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+\.ts\.net)(:\d{1,5})?", host.lower())
        return self.nombre + red[1] if self.nombre and red else None

    def _puerta(self, hacer: Callable[[Peticion], Any], firmada: bool = True, tope: int = CUERPO, panel: bool = False,
                delicada: bool = False):
        """firmada: solo el iPhone emparejado.  panel: solo con la sesión del panel; delicada: y con la passkey reciente."""
        async def atender(request: Request) -> Response:
            leido = False
            try:
                if not self._anfitrion_bueno(anfitrion(request.headers)):
                    raise Rechazo("DIRECCION", 421)
                consulta = request.scope["query_string"].decode("latin-1")
                ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() \
                    or (request.client.host if request.client else "")
                camino = request.scope["raw_path"].decode("latin-1") + (f"?{consulta}" if consulta else "")
                huella = request.headers.get("x-hucha-cuerpo", "")
                if firmada:                           # antes de leer nada: quien no es el iPhone no llena la memoria
                    await run_in_threadpool(lambda: self.acceso.comprobar_firma(
                        self.almacen.leer("firma"), request.method, camino, request.headers, huella))
                cuerpo = bytearray()
                try:
                    async with asyncio.timeout(LLEGAR if tope <= CUERPO else LLEGAR_COPIA):
                        async for trozo in request.stream():
                            cuerpo += trozo
                            if len(cuerpo) > tope:
                                raise Rechazo("GRANDE", 413)
                except TimeoutError:
                    raise Rechazo("LENTO", 408) from None
                leido = True
                if firmada and not hmac.compare_digest(hashlib.sha256(cuerpo).hexdigest().encode(), huella.encode()):
                    raise Rechazo("FIRMA")
                p = Peticion(bytes(cuerpo), {k: v[0] for k, v in parse_qs(consulta).items()}, request.headers,
                             ip[:45], request.path_params)

                def todo():
                    if firmada:
                        self.iphone_visto = int(time.time())
                    if panel:
                        self._aqui(p)
                        p.sesion = self.panel.sesion(p.cabeceras)
                        if delicada:
                            self.panel.exigir_confirmada(p.sesion)
                    return hacer(p)
                salida = await run_in_threadpool(todo)
                respuesta = salida if isinstance(salida, Response) else JSONResponse(salida)
            except Rechazo as e:
                respuesta = JSONResponse({"error": e.codigo}, e.estado)
            except Cerrado:
                respuesta = JSONResponse({"error": "CERRADO"}, 423)
            except (BankError, SwileError) as e:
                respuesta = JSONResponse({"error": e.code, "texto": e.message}, 502)
            except ValueError:
                respuesta = JSONResponse({"error": "DATOS"}, 422)
            except Exception as e:                # solo el tipo: el texto podría llevar datos
                log.error("fallo inesperado en %s: %s", request.scope["route"].path, type(e).__name__)
                respuesta = JSONResponse({"error": "INTERNO"}, 500)
            respuesta.headers.update(CABECERAS)
            if not leido:                         # queda algo por llegar y no se va a leer: se cuelga
                respuesta.headers["Connection"] = "close"
            return respuesta
        return atender

    def web(self) -> Starlette:
        async def salud(_request: Request) -> Response:
            return Response(status_code=204)

        def ruta(camino, hacer, metodo="GET", **como):
            return Route(camino, self._puerta(hacer, **como), methods=[metodo])

        def del_panel(camino, hacer, metodo="POST", **como):
            return ruta(f"/panel/api/{camino}", hacer, metodo, firmada=False, panel=True, **como)

        ficheros = {f.name: f.read_bytes() for f in WEB.iterdir() if f.suffix in TIPOS}

        async def pagina_panel(request: Request) -> Response:
            """La página, sin nada dentro. Por una dirección que no es la buena solo dice cuál es."""
            if not self._anfitrion_bueno(anfitrion(request.headers)):
                sitio = await run_in_threadpool(self._buena, anfitrion(request.headers))
                if sitio and self.nombre:
                    return RedirectResponse(f"https://{sitio}/", 302, headers=CABECERAS)
                r = pagina("Hucha se abre por la dirección segura",
                           "Entra con la dirección https de Tailscale, la que acaba en .ts.net. Las passkeys solo funcionan ahí.",
                           200, enlace=sitio and (f"https://{sitio}/", "Abrir el panel"))
                r.headers.update(CABECERAS)
                return r
            return Response(ficheros["panel.html"], media_type=TIPOS[".html"], headers=CABECERAS_PANEL)

        async def fichero(request: Request) -> Response:
            nombre = request.path_params["nombre"]
            if nombre not in ficheros or not self._anfitrion_bueno(anfitrion(request.headers)):
                return Response(status_code=404, headers=CABECERAS)
            cabeceras = dict(CABECERAS_PANEL)
            if nombre.endswith(".woff2"):
                cabeceras["Cache-Control"] = "private, max-age=604800"
            return Response(ficheros[nombre], media_type=TIPOS[Path(nombre).suffix], headers=cabeceras)

        @asynccontextmanager
        async def vida(_app):
            self.almacen.suceso("arranque")
            if not self.panel.configurado:
                if self.panel.con_codigo_de_umbrel:
                    log.warning("Falta crear el panel: el código es la contraseña que enseña Umbrel en la página de la app.")
                else:
                    log.warning("Código para crear el panel: %s", self.panel.codigo_nuevo())
            if self.acceso.emparejado:
                log.info("Cerrado hasta que abras la app en el iPhone.")
            if self.solo:
                self.reloj.arrancar()
            yield
            self.reloj.parar()

        return Starlette(lifespan=vida, routes=[
            Route("/salud", salud),
            Route("/", pagina_panel),
            Route("/panel/{nombre}", fichero),
            ruta("/panel/api/inicio", self.panel_inicio, firmada=False),
            ruta("/panel/api/empezar", self.panel_empezar, "POST", firmada=False),
            ruta("/panel/api/crear", self.panel_crear, "POST", firmada=False),
            ruta("/panel/api/reto", self.panel_reto, "POST", firmada=False),
            ruta("/panel/api/entrar", self.panel_entrar, "POST", firmada=False),
            del_panel("estado", self.panel_estado, "GET"),
            del_panel("salir", self.panel_salir),
            del_panel("salir-todas", self.panel_salir_todas),
            del_panel("confirmar/reto", self.panel_reto_confirmar),
            del_panel("confirmar", self.panel_confirmar),
            del_panel("sincronizar", self.sincronizar),
            del_panel("cerrar", self.panel_cerrar),
            del_panel("credencial", self.credencial, "PUT", delicada=True),
            del_panel("bancos", self.lista_bancos, "GET"),
            del_panel("bancos", self.conectar, delicada=True),
            del_panel("bancos/{id}", self.panel_quitar_banco, "DELETE", delicada=True),
            del_panel("swile", self.panel_quitar_swile, "DELETE", delicada=True),
            del_panel("iphone/codigo", self.panel_codigo_iphone, delicada=True),
            del_panel("iphone", self.panel_desvincular, "DELETE", delicada=True),
            del_panel("llaves/reto", self.panel_reto_llave, delicada=True),
            del_panel("llaves", self.panel_llave, delicada=True),
            del_panel("llaves/{id}", self.panel_quitar_llave, "DELETE", delicada=True),
            del_panel("clave", self.panel_clave, "PUT", delicada=True),
            ruta("/v1/recuperar", self.recuperar, "POST", firmada=False),
            ruta("/v1/emparejar", self.emparejar, "POST", firmada=False),
            ruta("/banco/vuelta", self.vuelta, firmada=False),
            ruta("/v1/abrir", self.abrir, "POST"),
            ruta("/v1/cerrar", self.cerrar, "POST"),
            ruta("/v1/estado", self.estado),
            ruta("/v1/cajas", self.cajas),
            ruta("/v1/copia", self.leer_copia),
            ruta("/v1/copia", self.poner_copia, "PUT", tope=CUERPO_COPIA),
            ruta("/v1/sincronizar", self.sincronizar, "POST"),
            ruta("/v1/bancos/credencial", self.credencial, "PUT"),
            ruta("/v1/bancos", self.lista_bancos),
            ruta("/v1/bancos", self.conectar, "POST"),
            ruta("/v1/bancos/{id}", self.quitar, "DELETE"),
            ruta("/v1/swile", self.swile, "PUT"),
            ruta("/v1/swile", self.quitar_swile, "DELETE"),
        ])


def pagina(titulo: str, texto: str, estado: int = 200, panel: bool = False,
           enlace: tuple[str, str] | None = None) -> HTMLResponse:
    """panel: se empezó en el panel, así que lleva un enlace para volver. Desde el iPhone no hace falta."""
    a, t = enlace or (("/", "Volver al panel") if panel else ("", ""))
    volver = f'<p><a href="{a}" style="display:inline-block;padding:13px 22px;border-radius:24px;background:#111;color:#fff;' \
             f'font-weight:600;text-decoration:none">{t}</a></p>' if a else ""
    return HTMLResponse(f"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Hucha</title>
<body style="font:17px -apple-system,sans-serif;display:grid;place-content:center;min-height:90vh;text-align:center;
color-scheme:light only;background:#fff"><h1 style="font-size:24px">{titulo}</h1><p>{texto}</p>{volver}""", estado)


def desde_entorno() -> Servidor:
    anfitriones = tuple(a.strip().lower() for a in os.environ.get("HUCHA_ANFITRIONES", "*.ts.net").split(",") if a.strip())
    return Servidor(Path(os.environ.get("HUCHA_DATOS", "datos")), anfitriones,
                    codigo_panel=os.environ.get("HUCHA_CODIGO_PANEL", ""),
                    nombre=os.environ.get("HUCHA_NOMBRE", ""))
