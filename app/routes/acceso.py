"""Acceso: crear la contraseña, entrar y salir.

  GET  /entrar     sin contraseña creada: «Crea tu contraseña»; si ya la hay, el formulario de entrada.
                   Con la sesión abierta redirige a `next` (o a /).
  POST /entrar     crea la contraseña (primera vez; pide el código de un solo uso que el servidor
                   deja en su consola y en `codigo-inicial.txt`) o comprueba la que se escribe.
                   Cuando el freno hace esperar (429), el formulario ofrece además el campo
                   «Código de desbloqueo» (`python -m app.auth dispositivo`, ver app/auth.py).
  POST /salir      cierra la sesión de este navegador.

/entrar es la única pantalla pública (ver AccessGate en app/main.py). No enseña
ningún dato de la app. Sus formularios son `data-native`: se envían como un
formulario normal, sin pasar por app.js, para que la cookie y la redirección las
gestione el navegador.
"""
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from .. import auth
from ..web import render

router = APIRouter()


def _pagina(request: Request, next_url: str, error: str = "", status_code: int = 200):
    return render(request, "acceso.html", {
        "crear": not auth.has_password(), "next": next_url, "error": error,
        "min_length": auth.MIN_LENGTH, "max_length": auth.MAX_LENGTH,
        "sin_cifrar": auth.plain_http(request),      # http por una red: se avisa antes de escribir nada
        "pedir_desbloqueo": status_code == 429 and auth.has_password(),
    }, status_code=status_code)


def _entrar(request: Request, next_url: str) -> RedirectResponse:
    """Abre la sesión, pone la cookie y manda a la pantalla que se quería ver. El navegador
    queda además como dispositivo conocido (su freno de intentos ya es solo suyo)."""
    token = auth.create_session(request.headers.get("user-agent", ""))
    response = RedirectResponse(next_url, status_code=303)
    secure = auth.is_https(request)
    auth.set_cookie(response, token, secure)
    auth.set_device_cookie(response, request, secure)
    return response


def _espera(request: Request, next_url: str, wait: int):
    return _pagina(request, next_url,
                   f"Demasiados intentos. Espera {auth.wait_text(wait)} y vuelve a probar.", status_code=429)


@router.get("/entrar")
def entrar(request: Request, next: str = ""):
    next_url = auth.safe_next(next)
    if auth.check_session(auth.current_token(request))[0]:
        return RedirectResponse(next_url, status_code=303)
    auth.ensure_setup_code()      # sin contraseña y sin código (base recién creada): se genera uno
    return _pagina(request, next_url)


@router.post("/entrar")
def entrar_enviar(request: Request, password: str = Form(""), repeat: str = Form(""), next: str = Form(""),
                  code: str = Form("")):
    next_url = auth.safe_next(next)
    client, known = auth.client_key(request)
    if not auth.has_password():
        # Crear la contraseña exige el código de un solo uso: quien llegue antes a esta
        # pantalla sin poder leer la consola o los ficheros del servidor no puede quedarse con Hucha.
        problem = auth.password_problem(password, repeat)
        if problem:
            return _pagina(request, next_url, problem, status_code=422)
        auth.ensure_setup_code()
        attempt = auth.try_setup_code(code, client, known)
        if attempt.blocked:
            return _espera(request, next_url, attempt.wait)
        if not attempt.ok:
            error = "Ese código no es el correcto. Está en la consola del servidor y en el fichero codigo-inicial.txt."
            if attempt.wait:
                error += f" Espera {auth.wait_text(attempt.wait)} antes de volver a probar."
            return _pagina(request, next_url, error, status_code=422)
        auth.set_password(password)
        auth.close_all_sessions()
        return _entrar(request, next_url)

    # Código de desbloqueo (lo saca el dueño en la máquina: `python -m app.auth dispositivo`):
    # este intento va con su propio contador y no espera por los fallos de otros.
    unlock = auth.unlock_client(code)
    if unlock:
        client, known = unlock, True
    attempt = auth.try_password(password, client, known)
    if attempt.ok:
        if unlock:
            auth.clear_unlock_code()
        return _entrar(request, next_url)
    if attempt.blocked:
        return _espera(request, next_url, attempt.wait)
    error = "Contraseña incorrecta."
    if attempt.wait:
        error += f" Espera {auth.wait_text(attempt.wait)} antes de volver a probar."
    return _pagina(request, next_url, error, status_code=422)


@router.post("/salir")
def salir(request: Request):
    auth.close_session(auth.current_token(request))
    response = RedirectResponse(auth.LOGIN_PATH, status_code=303)
    auth.clear_cookie(response, auth.is_https(request))
    return response
