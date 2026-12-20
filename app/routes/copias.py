"""Ajustes → Copias de seguridad: el botón «Hacer una copia ahora» (la tarjeta vive en ajustes.html)."""
from fastapi import APIRouter

from .. import backups
from ..web import redirect_ok

router = APIRouter()


@router.post("/ajustes/copias")
def copia_ahora():
    result = backups.run(force=True)
    if not result["ok"]:
        return redirect_ok("/ajustes", "No se ha podido hacer la copia. " + result["error"], "error")
    return redirect_ok("/ajustes", "Copia hecha")
