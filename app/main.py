"""Hucha: app personal de ahorro. Servidor web (FastAPI + plantillas).

Este fichero solo arma la aplicación. Cada pantalla vive en app/routes/<nombre>.py
y expone `router = APIRouter()`; aquí se incluyen todos automáticamente.
"""
import importlib
import ipaddress
import os
import pkgutil
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import auth, backups, bank_sync, db, fx, routes, seed, swile_sync, zona
from .web import STATIC_DIR

zona.apply()        # HUCHA_TZ: la zona horaria del proceso, antes de que nadie pregunte qué día es


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    zona.announce()
    # Sin contraseña todavía: hace falta un código de un solo uso para crearla (consola y fichero).
    auth.announce_setup_code(auth.ensure_setup_code(fresh=True))
    seed.seed_if_empty()      # datos de ejemplo solo la primera vez (sin cuentas)
    seed.ensure_accounts()
    fx.refresh_in_background()   # tipos de cambio: en un hilo, nunca dentro de una petición
    bank_sync.start_scheduler()  # bancos conectados: un hilo daemon, como mucho cada 6 h (no corre en tests ni sin red)
    swile_sync.start_scheduler() # Swile conectado: otro hilo daemon con las mismas reglas
    backups.start_scheduler()    # copia diaria de la base de datos en `copias/` (no corre en tests)
    try:
        yield
    finally:
        backups.stop_scheduler()
        bank_sync.stop_scheduler()
        swile_sync.stop_scheduler()


# Sin /docs ni /redoc: esas páginas cargan su interfaz de un CDN y aquí no se pide nada fuera.
# Tampoco /openapi.json: nadie lo usa y describe todas las rutas.
app = FastAPI(title="Hucha", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class SameOriginWrites:
    """Rechaza (403) cualquier petición que cambie datos y venga de OTRA web.

    Hucha no tiene usuarios ni tokens: sin esto, una página cualquiera abierta en
    el mismo navegador podría enviar un formulario oculto a /…/eliminar. Los
    navegadores dicen de dónde viene cada POST:
      * `Sec-Fetch-Site`: se acepta `same-origin` (la propia app) y `none` (acción directa del usuario);
      * si no está, `Origin`: su host debe ser el mismo que el de la petición.
    Sin ninguna de las dos cabeceras (curl, scripts, tests) la petición pasa: no
    viene de un navegador engañado. Los formularios sin JavaScript siguen
    funcionando porque el navegador también las envía. NO sustituye al inicio
    de sesión (AccessGate, más abajo): lo complementa, y también protege el
    propio formulario de /entrar.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS and not self._same_origin(scope):
            response = PlainTextResponse("Petición rechazada: viene de otra web.", status_code=403)
            await response(scope, receive, send)
            return
        await self.inner(scope, receive, send)

    @staticmethod
    def _same_origin(scope) -> bool:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        site = headers.get("sec-fetch-site", "").strip().lower()
        if site:
            return site in ("same-origin", "none")
        origin = headers.get("origin", "").strip()
        if not origin:
            return True
        host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip().lower()
        return bool(host) and urlsplit(origin).netloc.lower() == host


ENV_ALLOWED_HOSTS = "HUCHA_ALLOWED_HOSTS"     # nombres extra con los que se puede abrir Hucha, separados por comas
ENV_PUBLIC_URL = "HUCHA_PUBLIC_URL"           # dirección pública (https://hucha.ejemplo.org): su nombre también vale


def allowed_host(name: str) -> bool:
    """¿Se puede abrir Hucha con ese nombre (sin puerto)?

    Siempre valen: una dirección IP escrita tal cual, `localhost`, `*.localhost` y los nombres
    de la red local `*.local` (umbrel.local). Además, los de HUCHA_ALLOWED_HOSTS (nombres
    exactos, `*.dominio` para sus subdominios, o `*` para no comprobar nada) y el de
    HUCHA_PUBLIC_URL. Cualquier otro nombre se rechaza: es lo que usa una página de fuera que
    cambia su DNS para apuntar a la red de casa («DNS rebinding») y hablar con Hucha desde el
    navegador del dueño."""
    name = (name or "").strip().lower().rstrip(".")
    if not name:
        return False
    try:
        ipaddress.ip_address(name.split("%")[0])
        return True
    except ValueError:
        pass
    if name == "localhost" or name.endswith((".localhost", ".local")):
        return True
    extra = [h.strip().lower().rstrip(".") for h in os.environ.get(ENV_ALLOWED_HOSTS, "").split(",") if h.strip()]
    public = urlsplit(os.environ.get(ENV_PUBLIC_URL, "").strip()).hostname
    if public:
        extra.append(public.lower())
    for pattern in extra:
        if pattern == "*" or pattern == name:
            return True
        if pattern.startswith("*.") and name.endswith(pattern[1:]):
            return True
    return False


class HostGate:
    """Rechaza (400) las peticiones hechas con un nombre de máquina que Hucha no reconoce
    (ver `allowed_host`). El nombre es el de `X-Forwarded-Host` si lo pone el proxy de delante
    (una página en un navegador no puede escribir esa cabecera); si no, el de `Host`."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not allowed_host(auth.host_name(scope)):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse(
                "Hucha no reconoce el nombre con el que se la está llamando. Si es tuyo, "
                f"añádelo en la variable {ENV_ALLOWED_HOSTS} del servidor.", status_code=400)
            await response(scope, receive, send)
            return
        await self.inner(scope, receive, send)


class _BodyTooLarge(Exception):
    pass


class AccessGate:
    """Nada se ve ni se toca sin haber entrado con la contraseña.

    Público: exactamente /entrar (GET, HEAD y POST) y /static/*. Todo lo demás
    exige una sesión válida (cookie `hucha_s`, ver app/auth.py). Sin ella:
      * una navegación normal (GET) recibe 303 a /entrar?next=<ruta original>;
      * una petición de app.js (cabecera `X-Requested-With: Hucha`) o cualquier
        otra que no sea GET recibe 401 con `X-Hucha-Login: 1`, y app.js lleva
        el navegador entero a /entrar.
    Cuando la sesión se renueva (una vez por hora como mucho) se vuelve a mandar
    la cookie para que dure otros 30 días.

    Lo público es además pequeño: un POST a /entrar solo puede ser un formulario normal
    (`application/x-www-form-urlencoded`) de 16 kB como mucho, y los bytes se CUENTAN según
    llegan (un envío «chunked» sin `Content-Length` no se salta el tope).

    Con HUCHA_REQUIRE_HTTPS=1, nada que no sea /static se sirve por http sin cifrar (403).
    """

    def __init__(self, inner):
        self.inner = inner

    @staticmethod
    def is_public(method: str, path: str) -> bool:
        if path.startswith("/static/"):
            return True
        return path == auth.LOGIN_PATH and method in ("GET", "HEAD", "POST")

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.inner(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        secure = auth.is_https(scope)
        if auth.require_https() and not secure and not scope["path"].startswith("/static/"):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse(
                "Esta Hucha solo se abre por https (conexión cifrada). Usa su dirección https.", status_code=403)
            await response(scope, receive, send)
            return
        token = _cookie(headers.get("cookie", ""), auth.cookie_name(secure))
        valid, renewed = auth.check_session(token) if token else (False, False)
        if scope["type"] == "websocket":
            if valid:
                await self.inner(scope, receive, send)
            else:
                await send({"type": "websocket.close", "code": 1008})
            return
        method, path = scope["method"], scope["path"]
        if valid:
            if not renewed:
                await self.inner(scope, receive, send)
                return
            cookie = auth.cookie_header(token, secure).encode("latin-1")

            async def send_with_cookie(message):
                if message["type"] == "http.response.start":
                    message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", cookie)]}
                await send(message)

            await self.inner(scope, receive, send_with_cookie)
            return
        if self.is_public(method, path):
            if method == "POST":
                await self._public_post(scope, receive, send, headers)
                return
            await self.inner(scope, receive, send)
            return
        if method in ("GET", "HEAD") and headers.get("x-requested-with", "").strip().lower() != "hucha":
            target = path + ("?" + scope["query_string"].decode("latin-1") if scope.get("query_string") else "")
            target = auth.safe_next(target)
            url = auth.LOGIN_PATH + ("" if target == "/" else "?next=" + quote(target, safe=""))
            response = RedirectResponse(url, status_code=303)
        else:
            response = PlainTextResponse("Hay que entrar con la contraseña.", status_code=401,
                                         headers={"X-Hucha-Login": "1"})
        await response(scope, receive, send)


    async def _public_post(self, scope, receive, send, headers: dict) -> None:
        """Un POST sin sesión (/entrar): formulario normal y pequeño, contando lo que llega."""
        if _content_length(headers) > MAX_PUBLIC_BODY:
            await PlainTextResponse("Petición demasiado grande.", status_code=413)(scope, receive, send)
            return
        kind = headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/x-www-form-urlencoded":
            await PlainTextResponse("Ese tipo de envío no se admite aquí.", status_code=415)(scope, receive, send)
            return
        received = 0
        too_big = False
        started = False

        async def counting_receive():
            nonlocal received, too_big
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_PUBLIC_BODY:
                    too_big = True
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message):
            nonlocal started
            if too_big:                 # lo que la app conteste a un envío cortado no sale: va el 413
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.inner(scope, counting_receive, guarded_send)
        except _BodyTooLarge:
            pass
        if too_big and not started:
            await PlainTextResponse("Petición demasiado grande.", status_code=413,
                                    headers={"Connection": "close"})(scope, receive, send)


MAX_PUBLIC_BODY = 16 * 1024      # el formulario de /entrar no necesita más


def _content_length(headers: dict) -> int:
    try:
        return int(headers.get("content-length", "0") or 0)
    except ValueError:
        return 0


def _cookie(header: str, name: str) -> str:
    """Valor de una cookie dentro de la cabecera `Cookie` ('' si no está)."""
    for part in header.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value.strip().strip('"')
    return ""


def content_security_policy() -> str:
    """Lo que el navegador puede cargar: SOLO cosas de la propia app. No se nombra
    ningún servidor de fuera: estilos (app/static/tailwind.css) y fuentes
    (app/static/fonts/) son locales.

    'unsafe-inline' sigue permitido para los <script> y style="" en línea de las
    plantillas. `form-action` admite https: porque la conexión con el banco puede
    terminar en un formulario hacia el banco (un enlace o un 303 hacia el banco
    es una navegación normal y la política no la limita).
    """
    return CSP


CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self' https:",
])


SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"x-frame-options", b"DENY"),
]


# Solo por https: el navegador recuerda un año que a este nombre se entra cifrado.
HSTS = b"max-age=31536000"


class SecurityHeaders:
    """Cabeceras de seguridad en TODAS las respuestas, y `Cache-Control: no-store`
    en todo lo que no sea /static (páginas, redirecciones, descargas: llevan datos
    del dueño y no deben quedarse en ninguna caché). Por https, además
    `Strict-Transport-Security`.

    También en un fallo interno: si una ruta lanza una excepción que nadie atiende,
    la respuesta 500 se envía DESDE AQUÍ (con las cabeceras) y la excepción se vuelve
    a lanzar para que el servidor la registre; sin esto la escribiría la capa exterior
    de Starlette, que queda por fuera de este middleware."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        is_static = scope["path"].startswith("/static/")
        secure = auth.is_https(scope)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                skip = {name for name, _ in SECURITY_HEADERS} | {b"content-security-policy"}
                if not is_static:
                    skip.add(b"cache-control")
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in skip]
                headers += SECURITY_HEADERS
                if secure:
                    headers.append((b"strict-transport-security", HSTS))
                headers.append((b"content-security-policy", content_security_policy().encode("ascii")))
                if not is_static:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        started = False

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send_with_headers(message)

        try:
            await self.inner(scope, receive, tracking_send)
        except Exception:
            if not started:
                response = PlainTextResponse("Error interno de Hucha.", status_code=500)
                await response(scope, receive, tracking_send)
            raise


# El último añadido es el más externo: SecurityHeaders → HostGate → SameOriginWrites → AccessGate → rutas.
# Así un POST llegado de otra web se rechaza (403) antes de mirar la sesión, y
# hasta los 400/401/403 salen con las cabeceras de seguridad.
app.add_middleware(AccessGate)
app.add_middleware(SameOriginWrites)
app.add_middleware(HostGate)
app.add_middleware(SecurityHeaders)


@app.exception_handler(OverflowError)
async def _too_big(_: Request, __: OverflowError):
    """Un número que no cabe en SQLite (un id gigantesco en la URL, p. ej.) no existe: 404, no 500."""
    return JSONResponse({"detail": "No encontrado"}, status_code=404)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

for _module in sorted(pkgutil.iter_modules(routes.__path__), key=lambda m: m.name):
    _router = getattr(importlib.import_module(f"{routes.__name__}.{_module.name}"), "router", None)
    if _router is not None:
        app.include_router(_router)
