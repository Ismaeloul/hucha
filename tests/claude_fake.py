"""Cliente de Anthropic simulado para los tests (nunca hay una petición real).

Uso: el fixture `fake_claude` (en cada test que lo importe) sustituye `anthropic.Anthropic`,
y quita HUCHA_OFFLINE; la clave la guarda cada test con `set_key()` (después de crear su base). `fake.replies` es una cola de respuestas:
cada elemento es un texto, una excepción (se lanza), una función (recibe los parámetros de la
petición) o un objeto ya hecho.

Turnos con herramientas (el asistente): `tool_message(tool_use("nombre", {...}), ...)` es una
respuesta que pide herramientas (stop_reason "tool_use"); la siguiente de la cola contesta al
resultado. `tool_results(params)` saca de una petición los resultados que se le devolvieron.

Búsqueda web (la herramienta del servidor): `search_message(...)` y `search_reply({1: "comida"})`.
"""
import json
import types

import pytest


def message(text: str = "", stop_reason: str = "end_turn", model: str = "claude-prueba"):
    return types.SimpleNamespace(stop_reason=stop_reason, model=model, content=[
        types.SimpleNamespace(type="thinking", thinking=""),
        types.SimpleNamespace(type="text", text=text),
    ])


_ids = iter(range(1, 10 ** 9))


def tool_use(name: str, input: dict | None = None, id: str | None = None):
    """Un bloque tool_use como los del SDK (type, id, name, input)."""
    return types.SimpleNamespace(type="tool_use", id=id or f"toolu_prueba_{next(_ids)}", name=name,
                                 input=dict(input or {}))


def tool_message(*calls, text: str = "", stop_reason: str = "tool_use", output_tokens: int = 50,
                 input_tokens: int = 500):
    """Respuesta del modelo que pide una o varias herramientas (con su pensamiento y, si se da, texto)."""
    content = [types.SimpleNamespace(type="thinking", thinking="", signature="firma")]
    if text:
        content.append(types.SimpleNamespace(type="text", text=text))
    content += list(calls)
    return types.SimpleNamespace(stop_reason=stop_reason, model="claude-prueba", content=content,
                                 usage=types.SimpleNamespace(output_tokens=output_tokens, input_tokens=input_tokens))


def tool_results(params: dict) -> list[dict]:
    """Los bloques tool_result del último mensaje de una petición, con su contenido JSON ya leído
    en `data`."""
    last = params["messages"][-1]
    blocks = last["content"] if isinstance(last["content"], list) else []
    out = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            out.append({**b, "data": json.loads(b["content"])})
    return out


def status_error(cls_name: str, status: int):
    """Excepción de estado del SDK (401, 402, 404, 429, 500...) sin red."""
    import anthropic
    import httpx2
    request = httpx2.Request("POST", "https://api.invalid/v1/messages")
    response = httpx2.Response(status, request=request, json={"type": "error", "error": {"message": "secreto"}})
    cls = getattr(anthropic, cls_name)
    return cls("detalle interno sk-ant-PRUEBA", response=response, body=None)


def connection_error():
    import anthropic
    import httpx2
    return anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.invalid"))


def timeout_error():
    import anthropic
    import httpx2
    return anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.invalid"))


class FakeAnthropic:
    calls: list = []
    replies: list = []
    default = "ok"

    def __init__(self, **kwargs):
        FakeAnthropic.calls.append(("init", kwargs))
        self.messages = types.SimpleNamespace(create=self._create)
        self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=self._create))

    @staticmethod
    def _create(**params):
        if isinstance(params.get("messages"), list):
            # Foto de la conversación en ESTA petición: el bucle del asistente sigue añadiendo
            # mensajes a la misma lista.
            params = {**params, "messages": list(params["messages"])}
        FakeAnthropic.calls.append(("create", params))
        reply = FakeAnthropic.replies.pop(0) if FakeAnthropic.replies else FakeAnthropic.default
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, str):
            return message(reply)
        if callable(reply):
            return reply(params)
        return reply

    @classmethod
    def requests(cls) -> list[dict]:
        return [p for name, p in cls.calls if name == "create"]


def categorize_reply(mapping: dict):
    """Respuesta estructurada como la pediría categorizer: {"resultados": [...]}."""
    return json.dumps({"resultados": [{"comercio": k, "categoria": v} for k, v in mapping.items()]})


def search_message(text: str = "", searches=(), errors=(), requests: int | None = None,
                   stop_reason: str = "end_turn", input_tokens: int = 6000, output_tokens: int = 300):
    """Respuesta de un turno con la herramienta de búsqueda web del servidor, con la forma que da
    la documentación de Anthropic (web-search-tool, «Response»):

      text (lo que va a hacer) · por cada búsqueda: server_tool_use {id, name: "web_search",
      input: {query}} + web_search_tool_result {tool_use_id, content: [web_search_result {url,
      title, encrypted_content, page_age}]} · texto final troceado en bloques, el último con
      `citations` [{type: "web_search_result_location", url, title, encrypted_index, cited_text}]
      · usage.server_tool_use.web_search_requests.

    `searches`: [(consulta, [(url, título), ...]), ...]. `errors`: códigos de búsquedas que fallan
    (su `content` es un objeto {type: "web_search_tool_result_error", error_code}, no una lista;
    no se cobran). `requests`: lo que dice el contador (por defecto, las búsquedas sin error).
    `stop_reason="pause_turn"`: el turno queda a medias y hay que reenviarlo tal cual."""
    ns = types.SimpleNamespace
    content = [ns(type="thinking", thinking="", signature="firma"),
               ns(type="text", text="Voy a buscar estos comercios.", citations=None)]
    cited = None
    for query, results in searches:
        tool_id = f"srvtoolu_prueba_{next(_ids)}"
        content.append(ns(type="server_tool_use", id=tool_id, name="web_search", input={"query": query},
                          caller=ns(type="direct")))
        content.append(ns(type="web_search_tool_result", tool_use_id=tool_id, caller=ns(type="direct"), content=[
            ns(type="web_search_result", url=url, title=title, encrypted_content="CIFRADO", page_age=None)
            for url, title in results]))
        if results and cited is None:
            cited = results[0]
    for code in errors:
        tool_id = f"srvtoolu_prueba_{next(_ids)}"
        content.append(ns(type="server_tool_use", id=tool_id, name="web_search", input={"query": "x"},
                          caller=ns(type="direct")))
        content.append(ns(type="web_search_tool_result", tool_use_id=tool_id, caller=ns(type="direct"),
                          content=ns(type="web_search_tool_result_error", error_code=code)))
    if text:
        # El texto con citas llega partido en varios bloques: aquí, por la mitad de sus líneas.
        lines = text.split("\n")
        half = max(1, len(lines) // 2)
        first, second = "\n".join(lines[:half]), "\n".join(lines[half:])
        citations = [ns(type="web_search_result_location", url=cited[0], title=cited[1],
                        encrypted_index="INDICE", cited_text="texto citado")] if cited else None
        content.append(ns(type="text", text=first + ("\n" if second else ""), citations=None))
        if second:
            content.append(ns(type="text", text=second, citations=citations))
    made = len(list(searches)) if requests is None else requests
    return ns(stop_reason=stop_reason, model="claude-prueba", content=content,
              usage=ns(input_tokens=input_tokens, output_tokens=output_tokens,
                       server_tool_use=ns(web_search_requests=made, web_fetch_requests=0)))


def search_reply(answers: dict, **kwargs):
    """Respuesta de búsqueda que contesta `{número de comercio: categoría}` con las líneas que
    pide categorizer («#1 = comida») y una búsqueda por comercio."""
    text = "Esto es lo que he encontrado:\n" + "\n".join(f"#{n} = {cat}" for n, cat in answers.items())
    kwargs.setdefault("searches", [(f"comercio {n}", [(f"https://ejemplo.invalid/{n}", f"Ficha {n}")])
                                   for n in answers])
    return search_message(text, **kwargs)


@pytest.fixture()
def fake_claude(monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    monkeypatch.delenv("HUCHA_OFFLINE", raising=False)
    # Sin HUCHA_OFFLINE la app intentaría descargar los tipos de cambio de verdad en un hilo:
    # aquí solo se quiere dejar pasar al Claude de mentira.
    from app import fx
    monkeypatch.setattr(fx, "refresh_in_background", lambda force=False: False)
    FakeAnthropic.calls = []
    FakeAnthropic.replies = []
    FakeAnthropic.default = "ok"
    return FakeAnthropic


KEY = "sk-ant-PRUEBA-SECRETA-0000"


def set_key(key: str = KEY):
    from app import repo
    repo.set_setting("anthropic_api_key", key)
