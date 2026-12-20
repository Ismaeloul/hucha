"""Catálogo de interfaz (/dev/ui): todas las macros y comportamientos en una pantalla.

Sirve de documentación viva y de prueba de humo de _ui.html. No enlaza desde la app.

Solo existe si la variable de entorno HUCHA_DEV vale 1 al arrancar (los tests la
ponen en conftest.py). Sin ella las rutas /dev/... no se registran: 404.
"""
import os

from fastapi import APIRouter, Form, Request

from ..web import redirect_ok, render

ENABLED = os.environ.get("HUCHA_DEV") == "1"

router = APIRouter()


@router.get("/dev/ui")
def dev_ui(request: Request):
    return render(request, "dev_ui.html")


@router.get("/dev/ui/hoja")
def dev_hoja(request: Request):
    return render(request, "dev_hoja.html")


@router.post("/dev/ui/hoja")
def dev_hoja_guardar(request: Request, importe: str = Form(""), mensaje: str = Form("")):
    if not mensaje.strip():
        return render(request, "dev_hoja.html",
                      {"error": "Escribe un mensaje para continuar.", "importe": importe, "mensaje": mensaje},
                      status_code=422)
    return redirect_ok("/dev/ui", f"Guardado: {mensaje.strip()}")


@router.post("/dev/ui/eco")
def dev_eco(mensaje: str = Form("Hecho")):
    return redirect_ok("/dev/ui", mensaje.strip() or "Hecho")


if not ENABLED:
    router = None       # app/main.py solo incluye los módulos cuyo `router` no es None
