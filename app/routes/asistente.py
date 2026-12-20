"""Pregunta a Hucha: el chat del asistente.

GET  /asistente            pantalla del chat (historial de repo.chat_messages)
POST /asistente/preguntar  guarda la pregunta y la respuesta.
                           Con `Accept: application/json` (el fetch del propio chat)
                           contesta JSON; sin JavaScript es un formulario normal
                           que vuelve a /asistente con un 303.
POST /asistente/borrar     borra la conversación (con confirmación en la pantalla)

Tarjetas de propuestas (lo que el asistente quiere guardar, cambiar o borrar):
POST /asistente/propuesta/{id}/guardar    el dueño lo confirma: se valida otra vez y se guarda
POST /asistente/propuesta/{id}/cancelar   no se guarda nada
POST /asistente/propuesta/{id}/deshacer   deshace lo guardado (si se puede)
POST /asistente/propuestas/guardar-todo   guarda las pendientes de `ids` que no borran nada

Estas cuatro son formularios normales: 303 a /asistente con un aviso. Solo ellas
escriben; lo que diga el modelo no autoriza nada (app/assistant_actions.py).

Las respuestas salen de app/assistant.py (cálculo local o Claude con herramientas).
"""
import re
from typing import Annotated

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import assistant, repo
from .. import assistant_actions as actions
from ..web import redirect_ok, render, templates

router = APIRouter()

ProposalId = Annotated[int, Path(ge=1, le=2 ** 62)]


def _cards(ids: list[int]) -> list[dict]:
    return [p for p in (actions.get(i) for i in ids) if p]


def _save_all_ids(cards: list[dict]) -> str:
    """Ids para «Guardar todo»: las pendientes que solo AÑADEN algo (ni borran ni cambian
    cifras que ya existen: `own_tap`, ver assistant_actions.needs_own_tap), si hay más de una."""
    ids = [str(c["id"]) for c in cards if c["state"] == "pendiente" and not c["own_tap"]]
    return ",".join(ids) if len(ids) > 1 else ""


def _messages() -> list[dict]:
    msgs = repo.chat_messages(limit=100)
    for m in msgs:
        if m["role"] == "assistant":
            text, ids = assistant.split_stored(m["content"])
            m["html"] = assistant.to_html(text)
            m["cards"] = _cards(ids)
            m["save_all"] = _save_all_ids(m["cards"])
        else:
            m["html"], m["cards"], m["save_all"] = None, [], ""
    return msgs


@router.get("/asistente")
def asistente(request: Request):
    return render(request, "asistente.html", {
        "messages": _messages(),
        "mode": assistant.mode(),
        "sugerencias": assistant.SUGERENCIAS,
        "max_len": assistant.MAX_QUESTION,
    })


@router.post("/asistente/preguntar", include_in_schema=False)
def preguntar(request: Request, pregunta: str = Form(""), sugerencia: str = Form("")):
    wants_json = "application/json" in request.headers.get("accept", "")
    text = (sugerencia or pregunta or "").strip()[:assistant.MAX_QUESTION]
    if not text:
        if wants_json:
            return JSONResponse({"error": "Escribe una pregunta."}, status_code=422)
        return redirect_ok("/asistente", "Escribe una pregunta.", kind="aviso")
    history = repo.chat_messages(limit=12)
    reply = assistant.reply(text, history)
    repo.add_chat_message("user", text)
    repo.add_chat_message("assistant", reply.stored())
    if wants_json:
        cards = _cards(reply.proposals)
        macros = templates.get_template("_asistente_tarjetas.html").module
        return JSONResponse({
            "pregunta": text,
            "respuesta": reply.text,
            "html": str(assistant.to_html(reply.text)),
            "tarjetas": str(macros.tarjetas(cards, _save_all_ids(cards))) if cards else "",
            "propuestas": reply.proposals,
            "fuente": reply.source,
        })
    return RedirectResponse("/asistente#final", status_code=303)


@router.post("/asistente/borrar")
def borrar():
    repo.clear_chat()
    return redirect_ok("/asistente", "Conversación borrada")


# ───────────────────────── tarjetas ─────────────────────────

def _back(done: bool, text: str) -> RedirectResponse:
    return redirect_ok("/asistente", text, kind="ok" if done else "aviso")


@router.post("/asistente/propuesta/{pid}/guardar", include_in_schema=False)
def propuesta_guardar(pid: ProposalId):
    return _back(*actions.confirm(pid))


@router.post("/asistente/propuesta/{pid}/cancelar", include_in_schema=False)
def propuesta_cancelar(pid: ProposalId):
    return _back(*actions.cancel(pid))


@router.post("/asistente/propuesta/{pid}/deshacer", include_in_schema=False)
def propuesta_deshacer(pid: ProposalId):
    return _back(*actions.undo(pid))


def _of_one_message(ids: list[int]) -> list[int]:
    """De los ids pedidos, solo los que son tarjetas de UN mismo mensaje del asistente (el del
    primero): «Guardar todo» es el botón de un mensaje y nunca alcanza tarjetas de otro."""
    if not ids:
        return []
    for m in reversed(repo.chat_messages(limit=200)):
        if m["role"] == "assistant":
            own = assistant.split_stored(m["content"])[1]
            if ids[0] in own:
                return [i for i in ids if i in own]
    return []


@router.post("/asistente/propuestas/guardar-todo", include_in_schema=False)
def propuestas_guardar_todo(ids: str = Form("")):
    wanted = [int(n) for n in re.findall(r"\d{1,15}", ids[:400])][:actions.MAX_PROPOSALS * 2]
    saved, failed = actions.confirm_all(_of_one_message(wanted))
    if not saved and not failed:
        return _back(False, "No quedaba nada pendiente de guardar.")
    if failed:
        return _back(False, f"Guardadas {saved}; {failed} no se han podido guardar: mira su tarjeta.")
    return _back(True, "Guardado" if saved == 1 else f"Guardadas las {saved}")
