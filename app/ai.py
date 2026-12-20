"""Acceso común a Claude (API de mensajes de Anthropic) para las funciones de Hucha.

Lo usan la categorización automática (app/categorizer.py, también cuando busca comercios en
internet con la herramienta de búsqueda web de Anthropic), el resumen semanal
(app/routes/resumen.py) y la prueba de conexión de Ajustes. El chat del asistente
(app/assistant.py) sigue con su propio camino, que ya existía.

Reglas:
* Nunca hay red si HUCHA_OFFLINE=1 o no hay clave guardada.
* Cada función tiene su interruptor en ajustes (`ai_auto_categorize`, `ai_weekly_summary`).
* El ajuste `anthropic_model`, si el dueño lo rellena, manda sobre el modelo de cada tarea.
* Los errores se traducen a un motivo en español; jamás se muestra ni se registra el
  mensaje original del error (podría llevar cabeceras o la clave).
"""
from __future__ import annotations

import logging
import os
from typing import Any

from . import repo

log = logging.getLogger("hucha.ai")

# Modelo por tarea cuando el dueño no ha elegido uno en Ajustes.
MODELOS = {
    "categorizar": "claude-haiku-5-5",    # clasificación masiva y barata
    "resumen": "claude-sonnet-5-5",       # 2-4 frases, una petición de vez en cuando
    "chat": "claude-sonnet-5-5",          # el del asistente (app/assistant.py)
    # Buscar en internet los comercios que no se reconocen por el nombre. La búsqueda web la
    # admiten todos los modelos (Haiku incluido), pero aquí hay que leer resultados y decidir
    # con poco texto: un modelo intermedio acierta bastante más y son pocas peticiones.
    "buscar": "claude-sonnet-5-5",
}
# Lo que ofrece la lista de Ajustes. '' = automático: el modelo de cada tarea, de MODELOS.
OPCIONES_MODELO = [
    ("", "Automático · Haiku para categorizar, Sonnet para buscar comercios, el resumen y el chat"),
    ("claude-haiku-5-5", "Haiku 5.5 · el más rápido y barato, para todo"),
    ("claude-sonnet-5-5", "Sonnet 5.5 · equilibrado, para todo"),
    ("claude-opus-5-5", "Opus 5.5 · más capaz y bastante más caro"),
    ("claude-fable-5-2", "Fable 5.2 · el más potente y el más caro"),
]


def model_options(current: str = "") -> list[tuple[str, str]]:
    """Las opciones de la lista; si hay guardado un modelo que no está en ella, se conserva."""
    options = list(OPCIONES_MODELO)
    if current and current not in {value for value, _ in options}:
        options.append((current, f"{current} · elegido antes"))
    return options
# Interruptor de cada función en `settings` ('1' = activada).
INTERRUPTORES = {"categorizar": "ai_auto_categorize", "resumen": "ai_weekly_summary",
                 "buscar": "ai_auto_categorize"}

# ───────────────────────── búsqueda web (herramienta del servidor de Anthropic) ─────────────────────────
# Comprobado el 20 dic 2026 en https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool
#  * tipo vigente `web_search_20260318` (nombre `web_search`), sin cabecera beta, en todos los modelos;
#  * parámetros: max_uses (tope de búsquedas del turno; las fallidas también cuentan para el tope),
#    allowed_domains / blocked_domains (uno u otro), user_location {type: approximate, city, region,
#    country (ISO de dos letras), timezone (IANA)}, allowed_callers;
#  * desde `_20260209` la búsqueda se lanza por defecto desde ejecución de código («filtrado
#    dinámico»). Aquí se pide directa (`allowed_callers: ["direct"]`): la respuesta es la simple
#    (server_tool_use + web_search_tool_result + texto con citas) y `max_uses` cuenta todas;
#  * la respuesta puede acabar en `pause_turn`: se reenvía tal cual como mensaje del asistente;
#  * un fallo de la búsqueda NO es una excepción: llega un web_search_tool_result cuyo `content`
#    es un objeto {type: web_search_tool_result_error, error_code} en vez de una lista;
#  * cuántas se han hecho: usage.server_tool_use.web_search_requests.
WEB_SEARCH_TOOL = "web_search_20260318"
# Precio: 10 USD por cada 1.000 búsquedas, además de los tokens (los resultados cuentan como
# tokens de entrada). Una búsqueda que falla no se cobra. Misma página, misma fecha.
WEB_SEARCH_USD_POR_1000 = 10.0
# USD por millón de tokens (entrada, salida), para la cifra aproximada de coste que se enseña.
# Tabla de modelos de Anthropic a 3 nov 2026. Un modelo que no esté aquí no se estima.
PRECIOS_TOKENS = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-fable-5-2": (8.0, 40.0),
}
MAX_PAUSAS = 3                # veces que se reanuda un turno que el servidor ha dejado en pausa

_EFFORT_PREFIXES = ("claude-opus-5", "claude-sonnet-5", "claude-fable-5", "claude-mythos-5", "claude-haiku-5",
                    "claude-opus-4-5", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6")
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class ClaudeError(Exception):
    """Fallo al hablar con Claude. `str(exc)` es un motivo en español apto para el dueño.

    `incierto`: la petición pudo llegar a ejecutarse (se cortó la conexión o se agotó el tiempo),
    así que no se sabe lo que ha gastado. `usage`: lo que `create_search` ya había gastado en el
    turno cuando falló ({"entrada", "salida", "busquedas"}), o None."""
    incierto = False
    usage: dict | None = None


def offline() -> bool:
    return os.environ.get("HUCHA_OFFLINE") == "1"


def api_key() -> str:
    return (repo.get_setting("anthropic_api_key", "") or "").strip()


def enabled(task: str) -> bool:
    """¿Está activado el interruptor de esta función? (las que no tienen, siempre)."""
    setting = INTERRUPTORES.get(task)
    return True if setting is None else repo.get_setting(setting, "1") == "1"


def availability(task: str) -> tuple[bool, str, str]:
    """(se puede usar, estado, motivo en español). Estado: ok | sin_red | sin_clave | desactivado."""
    if offline():
        return False, "sin_red", "Hucha está arrancada en modo sin conexión y no puede hablar con Claude."
    if not api_key():
        return False, "sin_clave", "No hay clave de Anthropic en Ajustes."
    if not enabled(task):
        return False, "desactivado", "Está desactivado en Ajustes."
    return True, "ok", ""


def model_for(task: str) -> str:
    chosen = (repo.get_setting("anthropic_model", "") or "").strip()
    # La búsqueda web de ahora solo la admiten los modelos de la lista: con uno antiguo guardado
    # («elegido antes»), para buscar se usa el de la tarea en vez de mandar una petición que
    # Anthropic rechazaría.
    if task == "buscar" and chosen not in {value for value, _ in OPCIONES_MODELO}:
        chosen = ""
    return chosen or MODELOS.get(task, MODELOS["chat"])


def supports_effort(model: str) -> bool:
    return model.startswith(_EFFORT_PREFIXES)


def error_text(exc: BaseException, model: str = "") -> str:
    """Motivo en español de un fallo de la API. No usa nunca el texto del error."""
    if isinstance(exc, ClaudeError):
        return str(exc)
    try:
        import anthropic
    except ImportError:          # pragma: no cover - la dependencia está en requirements.txt
        return "Falta la biblioteca de Anthropic en el servidor."

    def is_(*names: str) -> bool:
        return any(isinstance(exc, cls) for cls in (getattr(anthropic, n, None) for n in names) if cls)

    # Más concreto primero (las clases de código derivan de las de estado).
    if is_("EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError",
           "LinkedOrganizationSpendLimitReachedError", "PaymentRequiredError"):
        return "Tu cuenta de Anthropic no tiene crédito o ha llegado a su límite de gasto."
    if is_("APITimeoutError"):
        return "Claude ha tardado demasiado en contestar."
    if is_("APIConnectionError"):
        return "No se ha podido conectar con Anthropic. ¿Hay internet?"
    if is_("AuthenticationError"):
        return "La clave no es válida o se ha revocado."
    if is_("PermissionDeniedError"):
        return "La clave no tiene permiso para usar la API."
    if is_("NotFoundError"):
        return (f"El modelo «{model}» no existe o tu cuenta no puede usarlo." if model
                else "El modelo no existe o tu cuenta no puede usarlo.")
    if is_("RateLimitError"):
        return "Demasiadas peticiones a Anthropic. Prueba dentro de un rato."
    if is_("BadRequestError"):
        return "Anthropic ha rechazado la petición. Revisa el modelo y el saldo de tu cuenta de Anthropic."
    if is_("APIStatusError"):
        status = getattr(exc, "status_code", 0) or 0
        if status == 402:
            return "Tu cuenta de Anthropic no tiene crédito o ha llegado a su límite de gasto."
        if status >= 500:
            return "Anthropic tiene problemas ahora mismo. Prueba más tarde."
        return f"Anthropic ha devuelto un error ({status})."
    return "Ha fallado algo inesperado al hablar con Claude."


def create(task: str, params: dict[str, Any], timeout: float, effort: str | None = "low") -> Any:
    """Una petición a la API de mensajes. Lanza ClaudeError con el motivo en español.

    `params` lleva messages, system, max_tokens y lo que haga falta; aquí se añaden
    el modelo, el esfuerzo y (en los modelos que lo admiten) el respaldo del servidor."""
    ok, _state, reason = availability(task)
    if not ok:
        raise ClaudeError(reason)
    model = model_for(task)
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key(), timeout=max(1.0, float(timeout)), max_retries=0)
        body = {"model": model, **params}
        if effort and supports_effort(model):
            body["output_config"] = {**body.get("output_config", {}), "effort": effort}
        if model in _FALLBACK_MODELS:
            response = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                   fallbacks="default", **body)
        else:
            response = client.messages.create(**body)
    except ClaudeError:
        raise
    except Exception as exc:  # red, clave, cuota...: solo el tipo al registro
        log.warning("Claude (%s) ha fallado: %s", task, type(exc).__name__)
        error = ClaudeError(error_text(exc, model))
        error.incierto = type(exc).__name__ == "APITimeoutError"     # enviada y sin respuesta
        raise error from None
    if getattr(response, "stop_reason", None) == "refusal":
        raise ClaudeError("Claude ha rechazado la petición.")
    return response


def web_search_tool(max_uses: int) -> dict:
    """Definición de la herramienta de búsqueda web para una petición (ver notas arriba).

    SIN `user_location`: Ajustes promete que de cada búsqueda solo sale el nombre del comercio
    con su ciudad. El país y la zona horaria del dueño no se mandan (la ciudad ya orienta la
    búsqueda)."""
    return {"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": max(1, int(max_uses)),
            "allowed_callers": ["direct"]}


def usage_of(response: Any) -> dict:
    """{"entrada", "salida", "busquedas"} de una respuesta. `busquedas` es None si la
    respuesta no trae el contador (no se puede saber cuántas se han hecho)."""
    usage = getattr(response, "usage", None)

    def number(obj: Any, name: str) -> int | None:
        value = getattr(obj, name, None)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    tools = getattr(usage, "server_tool_use", None)
    return {"entrada": number(usage, "input_tokens") or 0, "salida": number(usage, "output_tokens") or 0,
            "busquedas": number(tools, "web_search_requests") if tools is not None else None}


def cost_usd(model: str, entrada: int = 0, salida: int = 0, busquedas: int = 0) -> float:
    """Coste aproximado en dólares: búsquedas más tokens (los tokens, solo si se conoce el
    precio del modelo)."""
    total = max(0, busquedas) * WEB_SEARCH_USD_POR_1000 / 1000.0
    price = next((v for k, v in PRECIOS_TOKENS.items() if model.startswith(k)), None)
    if price:
        total += max(0, entrada) * price[0] / 1e6 + max(0, salida) * price[1] / 1e6
    return total


def create_search(task: str, params: dict[str, Any], max_uses: int, timeout: float,
                  effort: str | None = "medium") -> tuple[Any, dict]:
    """Una petición con búsqueda web. Devuelve (respuesta final, uso sumado de todo el turno).

    Reanuda el turno si el servidor lo deja en pausa (`pause_turn`), como mucho MAX_PAUSAS
    veces; `timeout` es para CADA petición. `max_uses` es el tope de búsquedas de TODO el turno:
    el de la API es por petición, así que cada reanudación se manda solo con las que quedan, y
    si no queda ninguna se devuelve la respuesta en pausa tal cual (quien llama ve que
    `stop_reason` no es `end_turn`). `uso["busquedas"]` es siempre un número; si alguna
    respuesta no traía el contador se cuenta su tope entero y `uso["estimado"]` es True.

    Lanza ClaudeError con el motivo en español; el error lleva en `usage` lo gastado hasta ahí."""
    messages = list(params.get("messages") or [])
    total: dict[str, Any] = {"entrada": 0, "salida": 0, "busquedas": 0, "estimado": False}
    left = max(1, int(max_uses))
    extra: dict[str, Any] = {}
    response = None
    for _ in range(MAX_PAUSAS + 1):
        tools = list(params.get("tools") or []) + [web_search_tool(left)]
        try:
            response = create(task, {**params, **extra, "messages": messages, "tools": tools},
                              timeout=timeout, effort=effort)
        except ClaudeError as exc:
            if exc.incierto:          # pudo buscar antes de cortarse: se cuenta el tope de esa petición
                total["busquedas"] += left
                total["estimado"] = True
            exc.usage = total
            raise
        used = usage_of(response)
        total["entrada"] += used["entrada"]
        total["salida"] += used["salida"]
        if used["busquedas"] is None:
            total["estimado"] = True
        spent = used["busquedas"] if used["busquedas"] is not None else left
        total["busquedas"] += spent
        left -= spent
        if getattr(response, "stop_reason", None) != "pause_turn" or left <= 0:
            return response, total
        # Sin mensaje nuevo del usuario: el servidor ve el bloque pendiente y sigue solo.
        messages = messages + [{"role": "assistant", "content": response.content}]
        container = getattr(getattr(response, "container", None), "id", None)
        if isinstance(container, str) and container:
            extra["container"] = container
    error = ClaudeError("La búsqueda en internet no ha terminado a tiempo.")
    error.usage = total
    raise error


def search_errors(response: Any) -> list[str]:
    """Códigos de error de las búsquedas de una respuesta (too_many_requests, max_uses_exceeded,
    unavailable…). Una búsqueda que sale bien trae una lista en `content`; una que falla, un objeto."""
    out = []
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", "") != "web_search_tool_result":
            continue
        content = getattr(block, "content", None)
        if not isinstance(content, (list, tuple)):
            code = getattr(content, "error_code", None)
            out.append(code if isinstance(code, str) else "desconocido")
    return out


def text_of(response: Any) -> str:
    return "".join(getattr(b, "text", "") or "" for b in (getattr(response, "content", None) or [])
                   if getattr(b, "type", "") == "text").strip()


def probe() -> tuple[bool, str]:
    """Una petición mínima de verdad con la clave y el modelo del asistente.
    Devuelve (funciona, texto para el dueño)."""
    if offline():
        return False, "No se puede probar: Hucha está arrancada en modo sin conexión."
    if not api_key():
        return False, "No hay clave guardada. Pega tu clave de Anthropic y guárdala primero."
    model = model_for("chat")
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key(), timeout=15.0, max_retries=0)
        body: dict[str, Any] = {"model": model, "max_tokens": 64,
                                "messages": [{"role": "user", "content": "Responde solo: ok"}]}
        if supports_effort(model):
            body["output_config"] = {"effort": "low"}
        response = client.messages.create(**body)
    except Exception as exc:
        log.warning("Prueba de conexión con Claude: %s", type(exc).__name__)
        return False, "No funciona: " + error_text(exc, model)
    used = getattr(response, "model", None) or model
    if not isinstance(used, str):
        used = model
    return True, f"Funciona. Ha contestado el modelo {used}."
