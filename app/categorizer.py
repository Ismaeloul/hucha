"""Categorización automática de los gastos.

Orden para un gasto sin categoría:
  1. las reglas que puso el dueño (mandan sobre todo);
  2. el tipo de comercio que dice el banco (`transactions.bank_mcc`, tabla MCC_CATEGORIES);
  3. las demás reglas guardadas (lo que dijo Claude, lo que se buscó, lo que enseñó un MCC) y
     un diccionario pequeño de comercios conocidos (son suposiciones);
  4. Claude, solo con el nombre del comercio;
  5. Claude buscando el comercio en internet (solo al pulsar «Categorizar», en segundo plano).

Solo se tocan movimientos `kind='gasto'` sin categoría cuyo `category_source` no es
'manual'. Nunca traspasos, ingresos ni reembolsos, nunca lo que el dueño eligió a mano.

Interfaz fija (la usa también la sincronización con el banco):
    merchant_key(description) -> str
    categorize_pending(use_claude=True, limit=None) -> {"reglas", "claude", "sin_categoria", "error"}
`categorize_pending` nunca lanza, no tarda más de ~25 s y no sale a la red con
HUCHA_OFFLINE=1, sin clave o con el ajuste `ai_auto_categorize` distinto de '1'.
Con `search=True` (el botón) además deja en marcha, en un hilo, la búsqueda en internet de
los comercios que Claude no reconoció; su avance y su resultado se guardan en el ajuste
`ai_categorizar_ultimo` y los enseña la tarjeta de Movimientos (`card_state`).

Minimización de datos (`claude_text_for` decide, movimiento a movimiento, y es la ÚNICA
puerta: la búsqueda en internet pasa por ella igual):
  * Nunca sale nada de una transferencia: basta una marca de transferencia en la
    descripción, en el texto original del banco o en su tipo de operación (VIR, SEPA,
    Bizum, «To …», «Payment from …», TRANSFER…). En los movimientos del banco la
    descripción es el nombre de la otra parte, que en una transferencia es una persona.
  * De un movimiento importado del banco solo sale algo si el banco lo marca como pago con
    tarjeta o recibo domiciliado (CARTE, CB, PRLV, CARD_PAYMENT…). Si no se sabe qué es,
    no sale.
  * De un gasto apuntado a mano sale la descripción que escribió el dueño (salvo que
    parezca una transferencia).
  * En todos los casos, solo el nombre limpio (`claude_text`): sin importes, fechas,
    cuentas, IBAN, tarjetas, números largos, correos ni teléfonos. Para buscarlo en internet
    sale el mismo nombre sin recortar y con su ciudad (`search_text_for`), limpio igual.
Aun así, el nombre de un comercio puede ser el de una persona (un médico, un autónomo
que cobra con tarjeta), y lo que el dueño escribe a mano sale tal cual lo escribe: no se
puede distinguir, y la pantalla de Ajustes lo dice.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime
from typing import Any, Callable

from . import ai, db, repo

log = logging.getLogger("hucha.categorias")

BATCH = 80                    # comercios por petición
TIME_BUDGET = 25.0            # segundos como mucho para todas las peticiones de una pasada
MAX_TOKENS_KEY = 5            # palabras que se quedan en la clave del comercio
MAX_KEY_LEN = 48
# Comercios que Claude no supo clasificar: {clave: {"t": "AAAA-MM-DD", "e": "simple" | "busqueda"}}
# (cuándo se preguntó y hasta dónde se llegó). Antes era una lista de claves: se lee igual y
# todas cuentan como «preguntadas sin buscar», así que la siguiente vez se buscan.
UNKNOWN_SETTING = "ai_comercios_sin_respuesta"
UNKNOWN_MAX = 3000
UNKNOWN = "desconocida"
STAGE_PLAIN, STAGE_SEARCH = "simple", "busqueda"
RETRY_DAYS = 30               # un comercio buscado y no encontrado no se vuelve a preguntar antes

# Búsqueda en internet (segunda etapa). Coste: ai.WEB_SEARCH_USD_POR_1000 más los tokens.
SEARCH_BATCH = 5              # comercios por petición
SEARCH_PER_MERCHANT = 2       # búsquedas como mucho por comercio (tope de la petición: 2 x comercios)
SEARCH_MAX_PER_RUN = 40       # búsquedas como mucho cada vez que se pulsa el botón
SEARCH_TIMEOUT = 120.0        # segundos por petición
SEARCH_TIME_BUDGET = 600.0    # segundos como mucho para toda la búsqueda de una pulsación
SEARCH_MAX_WORDS = 8          # palabras del nombre con ciudad que salen al buscar
SEARCH_MAX_LEN = 64
STATE_SETTING = "ai_categorizar_ultimo"          # avance y resultado de la última pulsación (JSON, solo cifras)

SOURCE_LABELS = {"manual": "Puesta por ti", "regla": "Por una regla", "claude": "Sugerida por Claude",
                 "mcc": "Por el tipo de comercio que dice el banco", "busqueda": "Buscado en internet"}
RULE_LABELS = {"manual": "Aprendida de ti", "claude": "Sugerida por Claude", "base": "Incluida en Hucha",
               "mcc": "Por el tipo de comercio que dice el banco", "busqueda": "Buscada en internet"}

_lock = threading.Lock()      # una sola pasada con Claude a la vez
_memory_lock = threading.Lock()                  # leer-cambiar-guardar la memoria de «sin respuesta»
_search_lock = threading.Lock()                  # una sola búsqueda en internet a la vez
_search_active = threading.Event()               # hay un hilo buscando en ESTE proceso


def _spawn(work: Callable[[], None]) -> None:
    """Lanza el trabajo en segundo plano (los tests lo sustituyen por una llamada directa)."""
    threading.Thread(target=work, name="hucha-buscar-comercios", daemon=True).start()


# ───────────────────────── limpieza del texto ─────────────────────────

# Palabras que pone el banco y no dicen nada del comercio.
_NOISE = {
    "paiement", "par", "carte", "cb", "achat", "achats", "facture", "factura", "carte bancaire",
    "prlv", "prelevement", "prelev", "sepa", "sdd", "europeen", "debit", "differe", "retrait", "dab",
    "compra", "pago", "tarjeta", "con", "en", "de", "du", "des", "la", "le", "les", "el", "los",
    "payment", "card", "purchase", "pos", "tpe", "contactless", "sans", "contact", "nfc", "apple pay",
    "google pay", "applepay", "googlepay", "www", "http", "https", "com", "net", "org",
    "sas", "sarl", "sa", "eurl", "sasu", "ltd", "inc", "gmbh", "sl", "srl", "bv",
    "ref", "reference", "mandat", "ech", "ics", "rum", "num", "no", "nr", "id", "fact", "eur", "euro",
    "euros", "cc", "cv", "fr", "es", "gb", "uk", "us", "usa", "ie", "irl", "lu", "lux", "nl", "nld",
    "de", "deu", "be", "bel", "it", "ita", "pt", "prt", "fra", "esp", "che", "ch",
}
# Ciudades y países que suelen ir al final («FNAC PARIS 15», «AMAZON LUXEMBOURG»).
_PLACES = {
    "paris", "lyon", "marseille", "lille", "toulouse", "nice", "nantes", "bordeaux", "strasbourg",
    "montpellier", "rennes", "grenoble", "rouen", "reims", "boulogne", "boulogne billancourt",
    "neuilly", "versailles", "nanterre", "montreuil", "vincennes", "levallois", "issy",
    "saint denis", "la defense", "cedex", "france", "francia", "madrid", "barcelona", "valencia",
    "sevilla", "malaga", "bilbao", "espana", "spain", "london", "londres", "dublin", "luxembourg",
    "luxemburgo", "amsterdam", "berlin", "bruxelles", "brussels", "lisboa", "lisbon", "milano",
    "roma", "geneve", "zurich", "ireland", "irlande", "netherlands", "germany", "allemagne",
}
# Ruido que se quita antes de partir en palabras.
_RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_RE_URL = re.compile(r"https?://\S+")
_RE_DATE = re.compile(r"\b\d{1,4}[/.\-]\d{1,2}(?:[/.\-]\d{1,4})?\b")
_RE_TIME = re.compile(r"\b\d{1,2}[:h]\d{2}\b")
_RE_MASK = re.compile(r"(?<![a-z])[x*#]{2,}\s*\d*|\*\s*\d+")
_RE_IBAN = re.compile(r"\b[a-z]{2}\d{2}(?:[ ]?[a-z0-9]{4}){2,}(?:[ ]?[a-z0-9]{1,4})?\b")
_RE_PHONE = re.compile(r"\+?\d[\d .\-]{6,}\d")
_RE_AMOUNT = re.compile(r"\b\d+[.,]\d{1,2}\b")
_RE_SPLIT = re.compile(r"[^a-z0-9&]+")

# Transferencias (a una persona o entre cuentas): no se mandan nunca a Claude.
_TRANSFER_WORDS = {"vir", "virement", "virt", "transfert", "transfer", "transferencia", "traspaso",
                   "bizum", "lydia", "paylib", "wero", "paypal me", "remise", "envoi", "envio",
                   "payment to", "payment from", "pago a", "sent to", "sent from",
                   "zahlung", "uberweisung", "remboursement", "loyer", "topup", "top up",
                   # familias ISO 20022 de transferencias (bank_transaction_code)
                   "rcdt", "icdt", "esct", "dmct", "xbct"}
# Así empiezan en Revolut los envíos entre personas: «To Laura García», «From Juan».
_TRANSFER_STARTS = {"to", "from"}
# Marcas con las que el banco señala un pago con tarjeta o un recibo domiciliado.
_CARD_WORDS = {"carte", "cb", "card", "tarjeta", "compra", "achat", "achats", "tpe", "pos",
               "prlv", "prelevement", "prelev", "sdd", "domiciliacion", "recibo",
               "ccrd", "mcrd", "posd", "posc", "rddt", "iddt", "esdd", "bbdd"}
_CARD_PHRASES = ("direct debit", "paiement par carte")


def _clean_tokens(description: str) -> list[str]:
    text = db.norm_text(description or "")
    text = _RE_EMAIL.sub(" ", text)
    text = _RE_URL.sub(" ", text)
    text = _RE_IBAN.sub(" ", text)
    text = _RE_MASK.sub(" ", text)
    text = _RE_DATE.sub(" ", text)
    text = _RE_TIME.sub(" ", text)
    text = _RE_AMOUNT.sub(" ", text)
    text = _RE_PHONE.sub(" ", text)
    text = text.replace("'", "").replace("’", "")
    tokens = [t for t in _RE_SPLIT.split(text) if t]
    return tokens


def _is_noise(tok: str) -> bool:
    if tok in _NOISE:
        return True
    digits = sum(c.isdigit() for c in tok)
    if digits == len(tok):            # números sueltos: referencias, terminales, códigos postales
        return True
    if digits >= 2:                   # «fr76», «tpe12345», «cb1234»: referencias
        return True
    if len(tok) == 1 and tok != "&":
        return True
    return False


def merchant_key(description: str) -> str:
    """Comercio normalizado: minúsculas, sin acentos, sin números de tarjeta o terminal,
    fechas, «CARTE», «CB», «PAIEMENT PAR CARTE», «ACHAT», ciudad o país al final ni
    números largos. '' si no queda nada con sentido."""
    try:
        tokens = [t for t in _clean_tokens(description) if not _is_noise(t)]
        # Frases de dos palabras que son ruido o lugar («apple pay», «saint denis»).
        joined = " ".join(tokens)
        for phrase in sorted((p for p in _NOISE | _PLACES if " " in p), key=len, reverse=True):
            joined = re.sub(rf"(^| ){re.escape(phrase)}( |$)", " ", joined).strip()
        tokens = [t for t in joined.split() if t]
        while len(tokens) > 1 and tokens[-1] in _PLACES:      # ciudad o país al final
            tokens.pop()
        tokens = [t for t in tokens if t != "&" or len(tokens) > 1]
        key = " ".join(tokens[:MAX_TOKENS_KEY])[:MAX_KEY_LEN].strip()
        if sum(c.isalpha() for c in key) < 2:
            return _short_name(description)
        return key
    except Exception:                 # nunca rompe a quien lo llama
        return ""


def _short_name(description: str) -> str:
    """Comercios cuyo nombre entero es una palabra de tres signos con cifras («Z9K», «B12»):
    la limpieza la toma por una referencia y no deja nada. Solo si es TODO lo que hay."""
    tokens = [t for t in _clean_tokens(description) if t not in _NOISE]
    if len(tokens) == 1 and len(tokens[0]) == 3 and tokens[0].isalnum() \
            and any(c.isalpha() for c in tokens[0]) and any(c.isdigit() for c in tokens[0]):
        return tokens[0]
    return ""


def is_transfer_text(description: str) -> bool:
    """¿Parece una transferencia (a una persona o entre cuentas)? Esas no salen nunca."""
    tokens = _clean_tokens(description)
    words = set(tokens)
    if words & _TRANSFER_WORDS:
        return True
    if tokens and tokens[0] in _TRANSFER_STARTS:
        return True
    joined = " ".join(tokens)
    if any(" " in w and w in joined for w in _TRANSFER_WORDS):
        return True
    # «SEPA» sin «PRLV»/«prélèvement» = transferencia SEPA, no un recibo de una empresa.
    if "sepa" in words and not words & {"prlv", "prelevement", "prelev", "sdd"}:
        return True
    return False


def claude_text(description: str) -> str:
    """Lo ÚNICO que se envía a Claude de un movimiento: el comercio limpio, o '' si no
    se debe enviar (transferencias, nada reconocible, algo que parezca un dato personal)."""
    if not description or is_transfer_text(description):
        return ""
    key = merchant_key(description)
    if not key or len(key) < 2:
        return ""
    if re.search(r"\d{3,}", key) or "@" in key:      # doble seguro: nada de números largos
        return ""
    return key


def is_card_text(text: str) -> bool:
    """¿Lleva el texto del banco una marca de pago con tarjeta o de recibo domiciliado?"""
    tokens = _clean_tokens(text)
    if set(tokens) & _CARD_WORDS:
        return True
    joined = " ".join(tokens)
    return any(p in joined for p in _CARD_PHRASES)


def _field(row: Any, name: str) -> str:
    try:
        return str(row[name] or "")
    except (KeyError, IndexError):
        return ""


def claude_text_for(row: Any) -> str:
    """Lo que se puede enviar a Claude de ESTE movimiento, o '' si no debe salir nada.

    `row`: fila o dict con description, raw_description, bank_code y external_id. Reglas en
    la cabecera del módulo: nunca transferencias; del banco, solo pagos con tarjeta o recibos."""
    raw, code = _field(row, "raw_description"), _field(row, "bank_code")
    if any(is_transfer_text(t) for t in (_field(row, "description"), raw, code) if t.strip()):
        return ""
    if _field(row, "external_id").startswith(("eb:", "ebp:")) and not is_card_text(f"{raw} {code}"):
        return ""
    return claude_text(_text(row))


def _text(row: Any) -> str:
    """Texto del que sale el comercio: la descripción (lo que ve el dueño) o, si está
    vacía, el texto original del banco."""
    desc = (row["description"] or "").strip()
    return desc or (row["raw_description"] or "")


# De dónde tiene que venir un movimiento para que su comercio se busque en internet: del banco
# o de Swile. Lo que el dueño escribe a mano («cena con Fulanita») no se busca nunca.
_SEARCH_PREFIXES = ("eb:", "ebp:", "sw:", "swp:")


def search_text(description: str) -> str:
    """Nombre del comercio para buscarlo en internet: como la clave, pero sin recortar a cinco
    palabras y sin quitar la ciudad del final (es lo que distingue un bar de otro). Misma
    limpieza: sin importes, fechas, tarjetas, números, correos ni teléfonos."""
    tokens = [t for t in _clean_tokens(description) if not _is_noise(t)]
    text = " ".join(tokens[:SEARCH_MAX_WORDS])[:SEARCH_MAX_LEN].strip()
    if sum(c.isalpha() for c in text) < 2 or re.search(r"\d{3,}", text) or "@" in text:
        return ""
    return text


def search_text_for(row: Any) -> str:
    """Lo que se puede enviar para BUSCAR el comercio de este movimiento, o '' si no se busca.

    La puerta es la de siempre (`claude_text_for`) y además el movimiento tiene que venir del
    banco o de Swile: lo escrito a mano no se busca. Sale el nombre del comercio tal como lo ve
    el dueño en la descripción (hasta SEARCH_MAX_WORDS palabras, con su ciudad). El texto
    original del banco NO se usa para alargarlo: lleva palabras que no son del comercio (formato
    del banco, a veces el nombre del titular). Si no hay descripción, sale solo la clave."""
    key = claude_text_for(row)
    if not key or not _field(row, "external_id").startswith(_SEARCH_PREFIXES):
        return ""
    description = _field(row, "description").strip()
    if not description or is_transfer_text(description):
        return key
    text = search_text(description)
    return text if len(text.split()) > len(key.split()) else key


# ───────────────────────── tipo de comercio según el banco (MCC) ─────────────────────────

# Código de tipo de comercio (ISO 18245, cuatro cifras) -> categoría de Hucha. El banco lo da en
# los pagos con tarjeta (Revolut; Boursobank no). Solo están los códigos que no admiten duda;
# todo lo demás (grandes almacenes, tiendas en general, servicios, hoteles, seguros, apuestas,
# cosas digitales, cuotas de clubes…) se queda sin entrada y lo decide el nombre del comercio.
_MCC_GROUPS: dict[str, tuple[str, ...]] = {
    "comida": (
        "5411",   # supermercados y tiendas de alimentación
        "5422",   # carnicerías y congelados
        "5441",   # dulces, frutos secos, confiterías
        "5451",   # lecherías
        "5462",   # panaderías y pastelerías
        "5499",   # otras tiendas de comida (ultramarinos, especialidades)
        "5811",   # catering
        "5812",   # restaurantes
        "5813",   # bares y locales de copas
        "5814",   # comida rápida
    ),
    "transporte": (
        "4011",   # ferrocarril
        "4111",   # transporte urbano y de cercanías (metro, tranvía, autobús)
        "4112",   # trenes de pasajeros
        "4121",   # taxis y coches con conductor
        "4131",   # autobuses de línea
        "4511",   # aerolíneas (las que no tienen código propio)
        "4784",   # peajes
        "4789",   # otros servicios de transporte
        "5541",   # gasolineras
        "5542",   # surtidores automáticos
        "5552",   # recarga de vehículos eléctricos
        "7523",   # aparcamientos
    ),
    "salud": (
        "5912",   # farmacias
        "5975",   # audífonos
        "5976",   # ortopedia
        "8011",   # médicos
        "8021",   # dentistas
        "8031",   # osteópatas
        "8041",   # quiroprácticos
        "8042",   # optometristas y oftalmólogos
        "8043",   # ópticas
        "8049",   # podólogos
        "8050",   # enfermería y cuidados
        "8062",   # hospitales
        "8071",   # laboratorios médicos y dentales
        "8099",   # otros servicios médicos
    ),
    "ropa": (
        "5611",   # ropa de hombre
        "5621",   # ropa de mujer
        "5631",   # complementos de mujer
        "5641",   # ropa de niño y bebé
        "5651",   # ropa para toda la familia
        "5655",   # ropa de deporte
        "5661",   # zapaterías
        "5691",   # ropa de hombre y mujer
        "5699",   # otras tiendas de ropa y complementos
    ),
    "ocio": (
        "7832",   # cines
        "7841",   # videoclubes
        "7922",   # teatros y venta de entradas
        "7929",   # orquestas y espectáculos
        "7932",   # billares
        "7933",   # boleras
        "7941",   # clubes y estadios deportivos
        "7991",   # atracciones turísticas y exposiciones
        "7994",   # salones recreativos
        "7996",   # parques de atracciones, ferias, circos
        "7998",   # acuarios y zoológicos
        "7999",   # otros servicios recreativos
        # 7995 (apuestas y juego) se deja fuera a propósito.
    ),
    "hogar": (
        "4814",   # teléfono e internet
        "4900",   # luz, gas, agua
        "5200",   # grandes superficies de bricolaje
        "5211",   # materiales de construcción
        "5231",   # pintura, cristal, papel pintado
        "5251",   # ferreterías
        "5261",   # viveros y jardín
        "5712",   # muebles
        "5713",   # suelos y moquetas
        "5714",   # cortinas y tapicería
        "5718",   # chimeneas y accesorios
        "5719",   # otros artículos para la casa
        "5722",   # electrodomésticos
        "6513",   # alquileres (agencias y administradores)
    ),
}
MCC_CATEGORIES: dict[str, str] = {code: cat for cat, codes in _MCC_GROUPS.items() for code in codes}
# Rangos enteros que son un solo tipo: cada aerolínea y cada empresa de alquiler de coches
# tiene su propio código.
_MCC_RANGES = ((3000, 3299, "transporte"),    # aerolíneas
               (3351, 3441, "transporte"))    # alquiler de coches


def mcc_category(mcc: Any) -> str | None:
    """Categoría de Hucha para un tipo de comercio del banco, o None si no hay una clara."""
    code = str(mcc or "").strip()
    if not re.fullmatch(r"\d{4}", code):
        return None
    if code in MCC_CATEGORIES:
        return MCC_CATEGORIES[code]
    number = int(code)
    return next((cat for low, high, cat in _MCC_RANGES if low <= number <= high), None)


# ───────────────────────── reglas incluidas (suposiciones) ─────────────────────────

# Palabra (o palabras seguidas) en la clave del comercio -> categoría. Son SUPOSICIONES
# razonables para comercios franceses y españoles; el dueño las corrige y Hucha aprende.
BASE_RULES: dict[str, str] = {
    # comida: súper, panaderías, restaurantes, reparto
    "carrefour": "comida", "lidl": "comida", "aldi": "comida", "leclerc": "comida", "auchan": "comida",
    "intermarche": "comida", "monoprix": "comida", "monop": "comida", "franprix": "comida",
    "picard": "comida", "casino": "comida", "super u": "comida", "hyper u": "comida", "u express": "comida",
    "naturalia": "comida", "biocoop": "comida", "grand frais": "comida", "mercadona": "comida",
    "eroski": "comida", "alcampo": "comida", "g20": "comida", "boulangerie": "comida",
    "mie caline": "comida", "restaurant": "comida", "restaurante": "comida", "brasserie": "comida",
    "bistrot": "comida", "pizza": "comida", "sushi": "comida", "kebab": "comida", "burger": "comida",
    "mcdonald": "comida", "mcdonalds": "comida", "kfc": "comida", "subway": "comida", "starbucks": "comida",
    "pokawa": "comida", "bagelstein": "comida", "pret manger": "comida", "deliveroo": "comida",
    "uber eats": "comida", "just eat": "comida", "glovo": "comida", "too good to go": "comida",
    "cafe": "comida", "traiteur": "comida", "epicerie": "comida", "bar": "comida", "pub": "comida",
    # transporte
    "sncf": "transporte", "ratp": "transporte", "navigo": "transporte", "uber": "transporte",
    "bolt": "transporte", "heetch": "transporte", "blablacar": "transporte", "ouigo": "transporte",
    "trainline": "transporte", "renfe": "transporte", "lime": "transporte", "dott": "transporte",
    "velib": "transporte", "totalenergies": "transporte", "esso": "transporte",
    "shell": "transporte", "bp": "transporte", "repsol": "transporte", "cepsa": "transporte",
    "carburant": "transporte", "peage": "transporte", "parking": "transporte",
    "air france": "transporte", "ryanair": "transporte", "easyjet": "transporte", "vueling": "transporte",
    # suscripciones
    "netflix": "suscripciones", "spotify": "suscripciones", "disney": "suscripciones",
    "disneyplus": "suscripciones", "apple": "suscripciones", "itunes": "suscripciones",
    "icloud": "suscripciones", "google": "suscripciones", "youtube": "suscripciones",
    "amazon prime": "suscripciones", "prime video": "suscripciones", "spliiit": "suscripciones",
    "sharesub": "suscripciones", "canal": "suscripciones", "deezer": "suscripciones",
    "chatgpt": "suscripciones", "openai": "suscripciones", "anthropic": "suscripciones",
    "claude": "suscripciones", "dazn": "suscripciones", "hbo": "suscripciones",
    # salud
    "pharmacie": "salud", "farmacia": "salud", "doctolib": "salud", "medecin": "salud",
    "docteur": "salud", "dentiste": "salud", "dentista": "salud", "clinique": "salud",
    "hopital": "salud", "laboratoire": "salud", "opticien": "salud", "optique": "salud", "optica": "salud",
    "kine": "salud", "osteopathe": "salud",
    # ropa
    "zara": "ropa", "h&m": "ropa", "hm": "ropa", "uniqlo": "ropa", "primark": "ropa", "kiabi": "ropa",
    "decathlon": "ropa", "pull and bear": "ropa", "pull&bear": "ropa", "bershka": "ropa", "mango": "ropa",
    "celio": "ropa", "jules": "ropa", "vinted": "ropa", "zalando": "ropa", "nike": "ropa", "adidas": "ropa",
    "galeries lafayette": "ropa", "printemps": "ropa",
    # hogar: alquiler, luz, internet, teléfono, casa
    "loyer": "hogar", "alquiler": "hogar", "edf": "hogar", "engie": "hogar", "totalenergies electricite": "hogar",
    "free": "hogar", "free mobile": "hogar", "orange": "hogar", "sfr": "hogar", "bouygues": "hogar",
    "sosh": "hogar", "red by sfr": "hogar", "movistar": "hogar", "vodafone": "hogar", "iberdrola": "hogar",
    "endesa": "hogar", "ikea": "hogar", "leroy merlin": "hogar", "castorama": "hogar", "action": "hogar",
    "conforama": "hogar", "darty": "hogar", "boulanger": "hogar", "veolia": "hogar",
    "assurance": "hogar", "maif": "hogar", "macif": "hogar",
    # ocio
    "cinema": "ocio", "ugc": "ocio", "pathe": "ocio", "gaumont": "ocio", "mk2": "ocio",
    "steam": "ocio", "playstation": "ocio", "nintendo": "ocio", "xbox": "ocio",
    "fnac": "ocio", "cultura": "ocio", "concert": "ocio", "ticketmaster": "ocio", "fever": "ocio",
    "musee": "ocio", "museo": "ocio", "theatre": "ocio", "bowling": "ocio",
}
# Las más concretas primero («uber eats» antes que «uber», «free mobile» antes que «free»).
_BASE_ORDER = sorted(BASE_RULES.items(), key=lambda kv: (-len(kv[0].split()), -len(kv[0])))


def _contains_phrase(key_tokens: list[str], phrase: str) -> bool:
    words = phrase.split()
    n = len(words)
    return any(key_tokens[i:i + n] == words for i in range(len(key_tokens) - n + 1))


def base_category(key: str) -> str | None:
    """Categoría del diccionario incluido para esta clave de comercio, o None."""
    if not key:
        return None
    tokens = key.split()
    for phrase, cat in _BASE_ORDER:
        if _contains_phrase(tokens, phrase):
            return cat
    return None


# ───────────────────────── reglas guardadas ─────────────────────────

_PRIORITY = {"manual": 0, "claude": 1, "base": 2}


def _load_rules(con) -> list[dict]:
    rows = con.execute(
        "SELECT r.id, r.pattern, r.source, r.origin, c.key AS category_key, c.id AS category_id"
        " FROM category_rules r JOIN categories c ON c.id = r.category_id").fetchall()
    return [dict(r) for r in rows]


def _best_rule(key: str, rules: list[dict], sources: tuple[str, ...] | None = None) -> dict | None:
    """La regla guardada que vale para una clave. Precedencia: manual > claude > base; dentro
    de cada origen, la regla más larga. Una regla vale si sus palabras son el principio de la
    clave («carrefour city» vale para «carrefour city express»), salvo las que salieron del tipo
    de comercio del banco, que solo valen para la clave exacta."""
    if not key:
        return None
    tokens = key.split()
    best = None
    for r in rules:
        if sources is not None and r["source"] not in sources:
            continue
        pt = r["pattern"].split()
        if not pt or tokens[:len(pt)] != pt:
            continue
        # Lo que enseñó el tipo de comercio de UN pago vale para ese comercio exacto, no para
        # nombres más largos que empiezan igual («uber» no decide «uber eats»).
        if r.get("origin") == "mcc" and len(pt) != len(tokens):
            continue
        rank = (_PRIORITY.get(r["source"], 3), -len(pt))
        if best is None or rank < best[0]:
            best = (rank, r)
    return best[1] if best is not None else None


def _match(key: str, rules: list[dict], cat_ids: dict[str, int]) -> tuple[int, int | None] | None:
    """(category_id, rule_id o None) para una clave: la regla guardada que valga (`_best_rule`)
    o, si no hay ninguna, el diccionario incluido."""
    rule = _best_rule(key, rules)
    if rule is not None:
        return rule["category_id"], rule["id"]
    cat = base_category(key)
    if cat and cat in cat_ids:
        return cat_ids[cat], None
    return None


_PENDING_WHERE = ("kind = 'gasto' AND category_id IS NULL"
                  " AND (category_source IS NULL OR category_source != 'manual')")


def _pending_rows(con, limit: int | None) -> list:
    sql = ("SELECT id, description, raw_description, bank_code, external_id, bank_mcc FROM transactions"
           f" WHERE {_PENDING_WHERE} ORDER BY date DESC, id DESC")
    args: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        args = (max(0, int(limit)),)
    return con.execute(sql, args).fetchall()


def count_pending(accounts: tuple[str, ...] | list[str] | None = None) -> int:
    """Gastos sin categoría que la categorización puede tocar; con `accounts` (claves de
    cuenta), solo los de esas cuentas."""
    try:
        sql, args = f"SELECT COUNT(*) FROM transactions WHERE {_PENDING_WHERE}", []
        if accounts:
            marks = ",".join("?" * len(accounts))
            sql += f" AND account_id IN (SELECT id FROM accounts WHERE key IN ({marks}))"
            args = list(accounts)
        with db.connect() as con:
            return con.execute(sql, args).fetchone()[0]
    except Exception:
        return 0


def _set_category(con, tx_id: int, cat_id: int, source: str) -> int:
    """Pone la categoría a un gasto que sigue pendiente. 1 si lo ha cambiado."""
    return con.execute(
        f"UPDATE transactions SET category_id = ?, category_source = ? WHERE id = ? AND {_PENDING_WHERE}",
        (cat_id, source, tx_id)).rowcount


def _save_auto_rule(con, key: str, cat_id: int, origin: str | None = None) -> None:
    """Guarda lo aprendido para ese comercio (origen: None = Claude por el nombre, 'mcc',
    'busqueda'). Nunca pisa una regla que ya exista (y menos una puesta por el dueño)."""
    if key:
        con.execute("INSERT OR IGNORE INTO category_rules (pattern, category_id, source, origin)"
                    " VALUES (?, ?, 'claude', ?)", (key, cat_id, origin))


def _apply_rules(con, rows: list, rules: list[dict], cat_ids: dict[str, int]) -> tuple[dict, list]:
    """Lo que se resuelve sin salir de casa, en este orden: regla del dueño, tipo de comercio
    del banco, resto de reglas y diccionario. Devuelve ({"reglas": n, "mcc": n}, filas que
    siguen sin categoría)."""
    done = {"reglas": 0, "mcc": 0}
    left = []
    hits: dict[int, int] = {}
    keys = {row["id"]: merchant_key(_text(row)) for row in rows}
    rest = []
    # Primera vuelta: lo que dice el banco de cada pago (salvo que el dueño tenga su regla). Va
    # antes para que lo que enseñe valga, en la segunda, para los demás gastos de ese comercio.
    for row in rows:
        key = keys[row["id"]]
        mcc_cat = mcc_category(_field(row, "bank_mcc"))
        if not mcc_cat or mcc_cat not in cat_ids or _best_rule(key, rules, ("manual",)) is not None:
            rest.append(row)
            continue
        if _set_category(con, row["id"], cat_ids[mcc_cat], "mcc"):
            done["mcc"] += 1
            # El tipo de comercio es un dato de ESTE pago (en un súper con gasolinera, unos pagos
            # son comida y otros gasolina). Solo se guarda como regla del comercio si no hay ya
            # una regla y el diccionario no dice otra cosa de ese nombre.
            if key and _best_rule(key, rules) is None and base_category(key) in (None, mcc_cat):
                _save_auto_rule(con, key, cat_ids[mcc_cat], "mcc")
                rules.append({"id": None, "pattern": key, "source": "claude", "origin": "mcc",
                              "category_key": mcc_cat, "category_id": cat_ids[mcc_cat]})
    for row in rest:
        key = keys[row["id"]]
        rule = _best_rule(key, rules)
        if rule is not None:
            cat_id, rule_id = rule["category_id"], rule["id"]
            # Una regla que salió del tipo de comercio o de una búsqueda lo sigue diciendo en
            # cada gasto, para que el dueño entienda de dónde viene.
            source = rule.get("origin") if rule.get("origin") in ("mcc", "busqueda") else "regla"
        else:
            base = base_category(key)
            if not base or base not in cat_ids:
                left.append(row)
                continue
            cat_id, rule_id, source = cat_ids[base], None, "regla"
        if _set_category(con, row["id"], cat_id, source):
            done["reglas"] += 1       # «mcc» cuenta solo los pagos cuyo propio tipo decidió
            if rule_id:
                hits[rule_id] = hits.get(rule_id, 0) + 1
    for rule_id, n in hits.items():
        con.execute("UPDATE category_rules SET hits = hits + ? WHERE id = ?", (n, rule_id))
    return done, left


# ───────────────────────── memoria de lo que Claude no supo ─────────────────────────

def _memory() -> dict[str, dict]:
    """{clave: {"t": día en que se preguntó ('' si no se sabe), "e": "simple" | "busqueda"}}."""
    try:
        data = json.loads(repo.get_setting(UNKNOWN_SETTING, "") or "{}")
    except (ValueError, TypeError):
        return {}
    if isinstance(data, list):        # formato anterior: solo las claves, preguntadas sin buscar
        return {str(k): {"t": "", "e": STAGE_PLAIN} for k in data if isinstance(k, str) and k}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not key or not isinstance(entry, dict):
            continue
        stage = STAGE_SEARCH if entry.get("e") == STAGE_SEARCH else STAGE_PLAIN
        out[key] = {"t": entry.get("t") if isinstance(entry.get("t"), str) else "", "e": stage}
    return out


def _update_memory(change: Callable[[dict[str, dict]], None]) -> None:
    with _memory_lock:
        memory = _memory()
        change(memory)
        if len(memory) > UNKNOWN_MAX:             # se quedan las más recientes
            keep = sorted(memory, key=lambda k: memory[k]["t"])[-UNKNOWN_MAX:]
            memory = {k: memory[k] for k in keep}
        repo.set_setting(UNKNOWN_SETTING, json.dumps(memory, ensure_ascii=False, sort_keys=True))


def _remember(keys, stage: str) -> None:
    """Apunta que estos comercios se han preguntado hoy y no se han sabido clasificar."""
    keys = list(keys)
    if keys:
        today = date.today().isoformat()
        _update_memory(lambda m: m.update({k: {"t": today, "e": stage} for k in keys}))


def _forget(keys) -> None:
    keys = list(keys)
    if keys:
        _update_memory(lambda m: [m.pop(k, None) for k in keys])


def _on_hold(entry: dict | None, today: date | None = None) -> bool:
    """¿Se buscó hace menos de RETRY_DAYS días y no se encontró? Entonces todavía no se repite."""
    if not entry or entry.get("e") != STAGE_SEARCH:
        return False
    try:
        asked = date.fromisoformat(entry.get("t") or "")
    except ValueError:
        return False
    return 0 <= ((today or date.today()) - asked).days < RETRY_DAYS


# ───────────────────────── Claude, solo con el nombre ─────────────────────────

SYSTEM_CATEGORIZAR = (
    "Clasificas comercios de los gastos con tarjeta de una persona que vive en Francia y viaja a España. "
    "Los nombres vienen del extracto del banco: recortados, sin acentos, a veces con la ciudad pegada. "
    "Para cada comercio de la lista elige UNA clave de categoría de las permitidas. "
    "Da siempre tu mejor suposición a partir del nombre: una palabra como café, bar, resto, pizza, tacos, "
    "boulangerie, tabac, pharmacie, coiffure, garage, bazar, hôtel, o el nombre de una cadena, basta para "
    "decidir aunque no conozcas ese local concreto. Restaurantes, bares, cafeterías, panaderías y tiendas "
    "de alimentación van en «comida»; salones recreativos, boleras, cines y similares, en «ocio». "
    "Usa «otros» para un comercio que se entiende qué es pero no encaja en ninguna (un bazar, un estanco, "
    "una peluquería). Usa «desconocida» solo cuando el nombre no dé ninguna pista del tipo de negocio "
    "(unas siglas, un nombre propio suelto): esos se buscarán después en internet, así que ahí no adivines. "
    "No inventes claves.")


def _schema(allowed: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "resultados": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "comercio": {"type": "string"},
                        "categoria": {"type": "string", "enum": allowed + [UNKNOWN]},
                    },
                    "required": ["comercio", "categoria"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["resultados"],
        "additionalProperties": False,
    }


def _category_list(cats: list[dict]) -> str:
    return "Categorías permitidas (clave: nombre):\n" + "\n".join(f"- {c['key']}: {c['name']}" for c in cats)


def _ask_claude(merchants: list[str], cats: list[dict], timeout: float, usage: dict | None = None) -> dict[str, str]:
    """{comercio: clave de categoría} validado. Lanza ai.ClaudeError. Si se pasa `usage`,
    suma en él los tokens gastados."""
    allowed = [c["key"] for c in cats]
    prompt = _category_list(cats) + "\n\nComercios (uno por línea):\n" + "\n".join(merchants)
    response = ai.create("categorizar", {
        "max_tokens": 8000,
        "system": SYSTEM_CATEGORIZAR,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {"format": {"type": "json_schema", "schema": _schema(allowed)}},
    }, timeout=timeout)
    if usage is not None:
        used = ai.usage_of(response)
        usage["entrada"] = usage.get("entrada", 0) + used["entrada"]
        usage["salida"] = usage.get("salida", 0) + used["salida"]
    if getattr(response, "stop_reason", None) == "max_tokens":
        raise ai.ClaudeError("La respuesta de Claude se ha cortado.")
    try:
        data = json.loads(ai.text_of(response))
        items = data["resultados"]
        if not isinstance(items, list):
            raise TypeError
    except (ValueError, TypeError, KeyError):
        raise ai.ClaudeError("Claude ha devuelto una respuesta que no se entiende.") from None
    asked = set(merchants)
    out: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        merchant, cat = item.get("comercio"), item.get("categoria")
        if not isinstance(merchant, str) or not isinstance(cat, str):
            continue
        merchant = merchant.strip()
        if merchant in asked and (cat in allowed or cat == UNKNOWN):   # lo demás se descarta
            out[merchant] = cat
    return out


# ───────────────────────── Claude, buscando en internet ─────────────────────────

SYSTEM_BUSCAR = (
    "Averiguas qué tipo de negocio es cada comercio de una lista, para clasificar los gastos con tarjeta "
    "de una persona que vive en Francia y viaja a España. Los nombres vienen del extracto del banco: "
    "recortados, sin acentos, a veces con la ciudad al final. Son sitios locales (restaurantes, bares, "
    "tiendas, bazares, salones recreativos…) que no se reconocen solo por el nombre: búscalos en internet. "
    "Haz una búsqueda por comercio con su nombre y su ciudad; una segunda solo si la primera no lo aclara, "
    "y nunca más de dos por comercio. No busques nada más que esos nombres. "
    "Después elige para cada uno UNA clave de las categorías permitidas: restaurantes, bares, cafeterías, "
    "panaderías y tiendas de alimentación van en «comida»; salones recreativos, boleras, cines y similares, "
    "en «ocio»; «otros» para un comercio que ya sabes qué es pero no encaja en ninguna (un bazar, un "
    "estanco). Usa «desconocida» solo si tras buscar sigues sin saber qué es. "
    "Termina con una línea por comercio, con su número, exactamente así: #3 = comida")

_RE_SEARCH_LINE = re.compile(r"#\s*(\d{1,3})\s*=\s*\W{0,3}([a-z0-9ñ_]+)")


# Fallos de la búsqueda que son del buscador (no de lo que se le pidió): se para y se prueba otro día.
_SEARCH_DOWN = {"too_many_requests", "unavailable", "desconocido"}


def _ask_search(texts: list[str], cats: list[dict], max_uses: int, timeout: float) -> dict:
    """Pregunta por unos pocos comercios dejando que Claude los busque en internet.
    Devuelve {"answers": {posición en `texts`: clave de categoría o UNKNOWN}, "invalid": posiciones
    con una respuesta que no es una clave permitida, "usage": uso del turno, "complete": contestó
    entera, "errors": códigos de las búsquedas que fallaron}. Lanza ai.ClaudeError."""
    allowed = {c["key"] for c in cats} | {UNKNOWN}
    prompt = (_category_list(cats) + f"\n- {UNKNOWN}: no se ha podido averiguar\n\nComercios:\n"
              + "\n".join(f"#{i + 1}: {text}" for i, text in enumerate(texts)))
    response, usage = ai.create_search("buscar", {
        "max_tokens": 8000,
        "system": SYSTEM_BUSCAR,
        "messages": [{"role": "user", "content": prompt}],
    }, max_uses=max_uses, timeout=timeout)
    answers: dict[int, str] = {}
    invalid: set[int] = set()
    # El texto llega troceado en varios bloques (cada trozo con sus citas): se lee todo junto.
    for number, cat in _RE_SEARCH_LINE.findall(db.norm_text(ai.text_of(response)).replace("ñ", "n")):
        index = int(number) - 1
        if not 0 <= index < len(texts):
            continue
        if cat in allowed:
            answers[index] = cat          # si lo repite, vale lo último que dice
            invalid.discard(index)
        elif index not in answers:
            invalid.add(index)
    errors = ai.search_errors(response)
    if errors:
        log.info("Búsqueda de comercios: %d búsquedas con error (%s)", len(errors), ", ".join(sorted(set(errors))))
    return {"answers": answers, "invalid": invalid, "usage": usage, "errors": errors,
            "complete": getattr(response, "stop_reason", None) == "end_turn"}


# ───────────────────────── estado de la última pulsación ─────────────────────────

def _save_state(state: dict) -> None:
    try:
        repo.set_setting(STATE_SETTING, json.dumps(state, ensure_ascii=False))
    except Exception as exc:          # el estado es informativo: no rompe la categorización
        log.warning("Estado de la categorización: %s", type(exc).__name__)


def run_state() -> dict | None:
    """Avance o resultado de la última vez que se pulsó «Categorizar» (solo cifras), o None.
    Si quedó a medias porque el servidor se paró, lo dice (`estado` = 'interrumpido')."""
    try:
        state = json.loads(repo.get_setting(STATE_SETTING, "") or "null")
    except (ValueError, TypeError):
        return None
    if not isinstance(state, dict):
        return None
    if state.get("estado") == "buscando" and not _search_active.is_set():
        state["estado"] = "interrumpido"
    return state


# Por qué no se preguntó a Claude (mismos motivos que el aviso de `summary_toast`).
_CLAUDE_UNUSED = {
    "sin_clave": "no hay clave de Anthropic en Ajustes.",
    "desactivado": "la categorización con Claude está desactivada en Ajustes.",
    "sin_red": "Hucha está arrancada sin conexión.",
    "ocupado": "ya había otra categorización en marcha.",
}


def _n(state: dict, name: str) -> int:
    value = state.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _money(usd: float) -> str:
    return f"{usd:.2f}".replace(".", ",") + " $"


def card_state() -> dict | None:
    """Lo que enseña la tarjeta de Movimientos sobre la última categorización, o None:
    {"running": bool, "when": "20 dic, 18:03" o '', "lines": [frases], "retry": bool (hay
    comercios buscados sin éxito que se pueden volver a intentar), "settings_link": bool (Claude no
    se usó por algo que se arregla en Ajustes)}."""
    state = run_state()
    if state is None:
        return None
    running = state.get("estado") == "buscando"
    lines = []
    done = []
    if _n(state, "reglas"):
        done.append(f"{_n(state, 'reglas')} por reglas")
    if _n(state, "mcc"):
        done.append(f"{_n(state, 'mcc')} por el tipo de comercio que dice el banco")
    if _n(state, "claude"):
        done.append(f"{_n(state, 'claude')} con Claude")
    if _n(state, "busqueda"):
        done.append(f"{_n(state, 'busqueda')} tras buscar en internet")
    if done:
        lines.append("Gastos categorizados: " + ", ".join(done) + ".")
    # Por qué no se ha preguntado a Claude, si no se ha preguntado: es lo primero que hay que
    # saber cuando quedan muchos sin categoría (el aviso que lo decía desaparece a los segundos).
    unused = _CLAUDE_UNUSED.get(state.get("claude_estado"))
    left = _n(state, "sin_categoria")
    settings_link = False
    if unused and left:
        lines.append(f"Claude no se ha usado: {unused} Por eso "
                     f"{_plural(left, 'gasto sigue', 'gastos siguen')} sin categoría.")
        settings_link = state.get("claude_estado") in ("sin_clave", "desactivado")
    total = _n(state, "comercios")
    if running:
        lines.append(f"Buscando {_plural(total, 'comercio', 'comercios')} en internet… "
                     f"({_n(state, 'hechos')} de {total}). Puedes seguir usando Hucha.")
    elif total:
        found, missing, skipped = _n(state, "encontrados"), _n(state, "no_encontrados"), _n(state, "sin_buscar")
        text = f"Búsqueda en internet: he encontrado {found} de {_plural(total, 'comercio', 'comercios')}"
        if missing:
            text += f"; {missing} sin encontrar"
        text += "."
        if state.get("estado") == "interrumpido":
            text += " Se quedó a medias: pulsa «Categorizar» para seguir."
        elif skipped and not state.get("error"):
            text += (f" {'Queda' if skipped == 1 else 'Quedan'} {skipped} por buscar"
                     f" (el tope es de {SEARCH_MAX_PER_RUN} búsquedas cada vez): pulsa «Categorizar» otra vez.")
        elif skipped:
            text += f" {'Queda' if skipped == 1 else 'Quedan'} {skipped} por buscar."
        lines.append(text)
    if state.get("error"):
        lines.append("Claude no ha funcionado: " + str(state["error"]))
    hold = _n(state, "en_espera")
    if hold and not running:
        lines.append(f"{_plural(hold, 'comercio ya se buscó', 'comercios ya se buscaron')} y no se supo qué "
                     f"{'es' if hold == 1 else 'son'}: no se "
                     f"{'vuelve' if hold == 1 else 'vuelven'} a buscar hasta dentro de {RETRY_DAYS} días.")
    by_hand = _n(state, "a_mano")
    if by_hand and not running:
        lines.append(f"{_plural(by_hand, 'comercio que escribiste', 'comercios que escribiste')} a mano no se "
                     f"{'busca' if by_hand == 1 else 'buscan'} en internet: lo que escribes tú puede ser el "
                     "nombre de una persona. Ponles la categoría a mano.")
    unsent = _n(state, "no_enviados")
    if unsent and not (unused and left):
        lines.append(f"{_plural(unsent, 'gasto no se envía', 'gastos no se envían')} a Claude porque "
                     f"{'es una transferencia o no trae' if unsent == 1 else 'son transferencias o no traen'} "
                     "nombre de comercio (los pagos con tarjeta sí se envían). "
                     f"{'Ese se pone' if unsent == 1 else 'Esos se ponen'} a mano o se le "
                     f"{'pide' if unsent == 1 else 'piden'} al asistente.")
    searches = _n(state, "busquedas")
    if searches or _n(state, "tokens_entrada"):
        cost = state.get("coste_usd")
        text = ("Coste aproximado: sin búsquedas" if not searches
                else "Coste aproximado: 1 búsqueda" if searches == 1
                else f"Coste aproximado: unas {searches} búsquedas")
        if isinstance(cost, (int, float)) and cost > 0:
            text += f", alrededor de {_money(max(cost, 0.01))} en tu cuenta de Anthropic"
        lines.append(text + ".")
    if not lines:
        return None
    when = ""
    try:
        moment = datetime.fromisoformat(str(state.get("cuando") or ""))
        when = f"{moment.day} {repo.MESES[moment.month - 1]}, {moment:%H:%M}"
    except (ValueError, IndexError, AttributeError, TypeError):
        pass
    return {"running": running, "when": when, "lines": lines, "retry": bool(hold) and not running,
            "settings_link": settings_link}


# ───────────────────────── la pasada completa ─────────────────────────

def _groups(rows: list) -> tuple[dict[str, dict], int]:
    """Agrupa por comercio los gastos que se pueden enviar: ({clave: {"ids": [...], "text":
    nombre para buscar, o '' si ese comercio no se busca en internet (solo está en gastos
    escritos a mano)}}, cuántos gastos NO se pueden enviar)."""
    groups: dict[str, dict] = {}
    unsent = 0
    for row in rows:
        key = claude_text_for(row)
        if not key:
            unsent += 1
            continue
        group = groups.setdefault(key, {"ids": [], "text": ""})
        group["ids"].append(row["id"])
        full = search_text_for(row)
        if len(full.split()) > len(group["text"].split()):
            group["text"] = full
    return groups, unsent


def _apply_answers(answered: dict[str, str], groups: dict[str, dict], source: str, origin: str | None) -> tuple[int, int]:
    """Guarda lo que ha dicho Claude: categoría de cada gasto y regla del comercio.
    Devuelve (gastos categorizados, comercios a los que se ha puesto categoría a algún gasto)."""
    changed = merchants = 0
    with db.connect() as con:
        cat_ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM categories")}
        for key, cat in answered.items():
            if cat == UNKNOWN or cat not in cat_ids or key not in groups:
                continue
            _save_auto_rule(con, key, cat_ids[cat], origin)
            n = sum(_set_category(con, tx_id, cat_ids[cat], source) for tx_id in groups[key]["ids"])
            changed += n
            merchants += 1 if n else 0        # si el dueño se adelantó, aquí no se ha encontrado nada
            con.execute("UPDATE category_rules SET hits = hits + ? WHERE pattern = ? AND source = 'claude'",
                        (n, key))
    return changed, merchants


def categorize_pending(use_claude: bool = True, limit: int | None = None, search: bool = False,
                       retry: bool = False) -> dict:
    """Categoriza los gastos pendientes. Nunca lanza.

    `search=True` (el botón de Movimientos): vuelve a preguntar todo lo que aún no se ha
    buscado en internet y deja buscando, en segundo plano, lo que Claude no reconozca por el
    nombre. `retry=True`: además olvida que algunos ya se buscaron sin éxito («Volver a intentar»).
    Sin `search` (la sincronización con el banco) solo se pregunta por los comercios nuevos y
    nunca se busca: no gasta búsquedas sin que nadie lo pida.

    Devuelve {"reglas", "mcc", "claude": gastos categorizados ahora por cada vía, "sin_categoria":
    los que quedan, "no_enviados": de esos, los que no se envían a Claude, "en_espera": comercios
    buscados hace poco sin éxito, "a_mano": comercios que Claude no reconoce y no se buscan porque
    solo están en gastos escritos a mano, "buscando": comercios que se están buscando, "error": str | None,
    "claude_estado": usado | sin_pendientes | no_pedido | sin_red | sin_clave | desactivado | ocupado | fallo}."""
    result: dict[str, Any] = {"reglas": 0, "mcc": 0, "claude": 0, "sin_categoria": 0, "no_enviados": 0, "a_mano": 0,
                              "en_espera": 0, "buscando": 0, "error": None, "claude_estado": "no_pedido"}
    usage = {"entrada": 0, "salida": 0}
    try:
        with db.connect() as con:
            cats = [dict(r) for r in con.execute("SELECT id, key, name FROM categories ORDER BY sort, id")]
            cat_ids = {c["key"]: c["id"] for c in cats}
            rows = _pending_rows(con, limit)
            rules = _load_rules(con)
            done, left = _apply_rules(con, rows, rules, cat_ids)
        result.update(done)
        result["sin_categoria"] = len(left)
        # Comercios que se pueden preguntar (limpios, nunca transferencias; del banco solo
        # pagos con tarjeta o recibos).
        groups, result["no_enviados"] = _groups(left)
        if retry:
            # «Volver a intentar»: los que se buscaron sin éxito vuelven a estar por buscar.
            _update_memory(lambda m: [e.update(e=STAGE_PLAIN) for k, e in m.items() if k in groups])
        memory = _memory()
        result["en_espera"] = sum(1 for k in groups if _on_hold(memory.get(k)))
        if not left:
            result["claude_estado"] = "sin_pendientes"
            return result
        if not use_claude:
            return result
        ok, state, _reason = ai.availability("categorizar")
        if not ok:
            result["claude_estado"] = state
            return result
        # Sin `search`, una sola vez por comercio. Con `search`, todo lo que no se ha buscado.
        ask = [k for k in groups if not _on_hold(memory.get(k))
               and (k not in memory or (search and memory[k]["e"] == STAGE_PLAIN)
                    or (memory[k]["e"] == STAGE_SEARCH))]
        if not ask:
            result["claude_estado"] = "sin_pendientes"
            return result
        if _search_active.is_set() or not _lock.acquire(blocking=False):
            result["claude_estado"] = "ocupado"
            return result
        failure = None
        try:
            deadline = time.monotonic() + TIME_BUDGET
            answered: dict[str, str] = {}
            for i in range(0, len(ask), BATCH):
                remaining = deadline - time.monotonic()
                if remaining < 3:
                    break
                batch = ask[i:i + BATCH]
                try:
                    got = _ask_claude(batch, cats, timeout=min(remaining, 20.0), usage=usage)
                except ai.ClaudeError as exc:
                    failure = str(exc)
                    break
                # Al pulsar el botón, lo que Claude se calla (o contesta mal) de una lista que sí
                # ha contestado cuenta como no sabido, para que pase a la búsqueda.
                answered.update({k: got.get(k, UNKNOWN) for k in batch} if search else got)
            result["claude"], _ = _apply_answers(answered, groups, "claude", None)
            known = {k for k, c in answered.items() if c != UNKNOWN}
            _forget(known)
            _remember({k for k, c in answered.items() if c == UNKNOWN}, STAGE_PLAIN)
        finally:
            _lock.release()
        result["sin_categoria"] = max(0, result["sin_categoria"] - result["claude"])
        if failure:
            result["error"] = failure
            result["claude_estado"] = "fallo"
        else:
            result["claude_estado"] = "usado"
        if search and not failure:
            memory = _memory()
            plain = [k for k in groups if memory.get(k, {}).get("e") == STAGE_PLAIN]
            pending = [k for k in plain if groups[k]["text"]]     # lo escrito a mano no se busca
            result["a_mano"] = len(plain) - len(pending)
            # Primero los comercios con más gastos: si el tope corta, que corte lo que menos pesa.
            pending.sort(key=lambda k: -len(groups[k]["ids"]))
            result["buscando"] = _start_search([{"key": k, **groups[k]} for k in pending], cats, result, usage)
        return result
    except Exception as exc:          # la interfaz promete no lanzar nunca
        log.warning("Categorización: %s", type(exc).__name__)
        result["error"] = "No se ha podido terminar la categorización."
        result["claude_estado"] = "fallo" if result["claude_estado"] == "no_pedido" else result["claude_estado"]
        return result
    finally:
        if search and not result["buscando"] and not _search_active.is_set():
            _save_state(_state_from(result, usage))


def _state_from(result: dict, usage: dict, estado: str = "hecho") -> dict:
    model = ai.model_for("categorizar")
    return {"estado": estado, "cuando": datetime.now().isoformat(timespec="minutes"),
            "reglas": result.get("reglas", 0), "mcc": result.get("mcc", 0), "claude": result.get("claude", 0),
            "no_enviados": result.get("no_enviados", 0), "en_espera": result.get("en_espera", 0),
            "sin_categoria": result.get("sin_categoria", 0), "claude_estado": result.get("claude_estado"),
            "a_mano": result.get("a_mano", 0),
            "comercios": 0, "hechos": 0, "encontrados": 0, "no_encontrados": 0, "sin_buscar": 0, "busqueda": 0,
            "busquedas": 0, "tokens_entrada": usage.get("entrada", 0), "tokens_salida": usage.get("salida", 0),
            "coste_usd": round(ai.cost_usd(model, usage.get("entrada", 0), usage.get("salida", 0)), 4),
            "error": result.get("error")}


def _start_search(merchants: list[dict], cats: list[dict], result: dict, usage: dict) -> int:
    """Deja buscando en segundo plano estos comercios ([{"key", "text", "ids"}]). Devuelve
    cuántos se van a buscar (0 si no hay ninguno o ya hay otra búsqueda en marcha)."""
    if not merchants or not _search_lock.acquire(blocking=False):
        return 0
    try:
        state = _state_from(result, usage, "buscando")
        state["comercios"] = state["sin_buscar"] = len(merchants)
        _search_active.set()
        _save_state(state)
        _spawn(lambda: _search_run(merchants, cats, state))
    except Exception:
        _search_active.clear()
        _search_lock.release()
        raise
    return len(merchants)


def _still_pending(ids: list[int]) -> bool:
    """¿Sigue sin categoría alguno de estos gastos? (el dueño puede haberlos puesto entretanto)"""
    marks = ",".join("?" * len(ids))
    with db.connect() as con:
        return con.execute(f"SELECT 1 FROM transactions WHERE id IN ({marks}) AND {_PENDING_WHERE} LIMIT 1",
                           ids).fetchone() is not None


def _search_run(merchants: list[dict], cats: list[dict], state: dict) -> None:
    """El hilo de la búsqueda: de pocos en pocos, guardando lo que encuentra y el avance tras
    cada petición. Para al llegar al tope de búsquedas, al tope de tiempo o al primer fallo;
    lo que no llega a buscar se queda para la siguiente pulsación."""
    model = ai.model_for("buscar")
    plain_cost = state.get("coste_usd") or 0.0
    tokens = {"entrada": 0, "salida": 0}

    def spend(used: dict | None) -> int:
        """Apunta lo gastado en una petición (también en la que falla). Devuelve las búsquedas."""
        if not used:
            return 0
        tokens["entrada"] += used.get("entrada") or 0
        tokens["salida"] += used.get("salida") or 0
        searches = used.get("busquedas") or 0
        state["busquedas"] += searches
        state["tokens_entrada"], state["tokens_salida"] = tokens["entrada"], tokens["salida"]
        state["coste_usd"] = round(plain_cost + ai.cost_usd(model, tokens["entrada"], tokens["salida"],
                                                           state["busquedas"]), 4)
        return searches

    try:
        deadline = time.monotonic() + SEARCH_TIME_BUDGET
        budget = SEARCH_MAX_PER_RUN
        position = 0
        while position < len(merchants) and budget > 0 and deadline - time.monotonic() > 15:
            batch = merchants[position:position + min(SEARCH_BATCH, budget)]
            position += len(batch)
            asked = [m for m in batch if _still_pending(m["ids"])]
            # Lo que el dueño ha categorizado entretanto ya no es un comercio por buscar.
            state["comercios"] -= len(batch) - len(asked)
            state["sin_buscar"] -= len(batch) - len(asked)
            stop = False
            if asked:
                max_uses = max(1, min(len(asked) * SEARCH_PER_MERCHANT, budget))
                try:
                    got = _ask_search([m["text"] for m in asked], cats, max_uses,
                                      timeout=min(SEARCH_TIMEOUT, max(15.0, deadline - time.monotonic())))
                except ai.ClaudeError as exc:
                    spend(exc.usage)          # lo que se gastó antes de fallar también cuenta
                    state["error"] = str(exc)
                    break
                searches = spend(got["usage"])
                budget -= searches
                answers = got["answers"]
                by_key = {m["key"]: m for m in asked}
                answered = {m["key"]: answers[i] for i, m in enumerate(asked) if i in answers}
                # Solo se da un comercio por «buscado y no encontrado» si de verdad se buscó: la
                # respuesta llegó entera, hubo búsquedas y ninguna falló. Si el buscador no
                # contestó (límite, caído), se quedan como estaban para otro día.
                searched = got["complete"] and searches > 0 and not set(got["errors"]) - {"max_uses_exceeded"}
                if searched:          # contestó entera: lo que se calla es que no lo sabe
                    answered = {m["key"]: answered.get(m["key"], UNKNOWN) for i, m in enumerate(asked)
                                if i in answers or i not in got["invalid"]}
                changed, found = _apply_answers(answered, by_key, "busqueda", "busqueda")
                known = [k for k, c in answered.items() if c != UNKNOWN]
                _forget(known)
                missing = [k for k, c in answered.items() if c == UNKNOWN] if searched else []
                _remember(missing, STAGE_SEARCH)
                state["busqueda"] += changed
                state["encontrados"] += found
                state["no_encontrados"] += len(missing)
                state["sin_buscar"] -= len(known) + len(missing)
                if set(got["errors"]) & _SEARCH_DOWN or (got["complete"] and searches == 0 and not known):
                    state["error"] = "El buscador de internet no ha contestado. Prueba más tarde."
                    stop = True
            state["hechos"] = state["comercios"] - max(0, state["sin_buscar"])
            _save_state(state)
            if stop:
                break
    except Exception as exc:          # un hilo no debe morir en silencio dejando «buscando» para siempre
        log.warning("Búsqueda de comercios: %s", type(exc).__name__)
        state["error"] = "No se ha podido terminar la búsqueda."
    finally:
        state["estado"] = "hecho"
        state["comercios"] = max(0, state["comercios"])
        state["sin_buscar"] = max(0, state["sin_buscar"])
        state["en_espera"] = state.get("en_espera", 0) + state["no_encontrados"]   # ya no se repiten en 30 días
        state["sin_categoria"] = max(0, state.get("sin_categoria", 0) - state["busqueda"])
        log.info("Búsqueda de comercios: %d comercios, %d encontrados, %d sin encontrar, %d búsquedas,"
                 " %d tokens de entrada y %d de salida", state["comercios"], state["encontrados"],
                 state["no_encontrados"], state["busquedas"], tokens["entrada"], tokens["salida"])
        _save_state(state)
        _search_active.clear()
        _search_lock.release()


def summary_toast(r: dict) -> tuple[str, str]:
    """(texto, tipo) del aviso tras pulsar «Categorizar»."""
    parts = []
    if r.get("reglas"):
        parts.append(f"{r['reglas']} por reglas")
    if r.get("mcc"):
        parts.append(f"{r['mcc']} por el tipo de comercio del banco")
    if r.get("claude"):
        parts.append(f"{r['claude']} con Claude")
    left = r.get("sin_categoria", 0)
    parts.append(f"{left} sin categoría" if left else "ninguno sin categoría")
    text = ", ".join(parts)
    text = text[0].upper() + text[1:] + "."
    state = r.get("claude_estado")
    if state == "fallo":
        return text + " Claude no ha funcionado: " + (r.get("error") or "error desconocido."), "aviso"
    notes = {
        "sin_clave": " Claude no se ha usado: no hay clave en Ajustes.",
        "desactivado": " Claude no se ha usado: está desactivado en Ajustes.",
        "sin_red": " Claude no se ha usado: Hucha está sin conexión.",
        "ocupado": " Claude no se ha usado: ya había otra categorización en marcha.",
    }
    if state in notes and left:
        return text + notes[state], "aviso"
    if r.get("buscando"):
        n = r["buscando"]
        text += (f" Buscando {_plural(n, 'comercio', 'comercios')} en internet: "
                 "el resultado saldrá aquí mismo en unos minutos.")
    elif left:
        if r.get("en_espera"):
            n = r["en_espera"]
            text += f" {_plural(n, 'comercio ya se buscó', 'comercios ya se buscaron')} sin éxito."
        if r.get("no_enviados"):
            n = r["no_enviados"]
            text += f" {_plural(n, 'no se envía', 'no se envían')} a Claude (transferencias y sin nombre de comercio)."
    return text, "ok"


# ───────────────────────── aprender de lo que hace el dueño ─────────────────────────

def learn(tx_id: int, category_key: str | None) -> int:
    """El dueño ha puesto (o quitado) la categoría de un gasto a mano.

    Marca ese movimiento como 'manual'. Si puso una categoría, guarda/actualiza la regla
    (origen 'manual') de su comercio y la aplica a los OTROS gastos del mismo comercio
    que están sin categoría o los categorizó una regla o Claude (nunca a los manuales).
    Devuelve cuántos movimientos más ha cambiado."""
    with db.connect() as con:
        row = con.execute("SELECT id, kind, description, raw_description FROM transactions WHERE id = ?",
                          (tx_id,)).fetchone()
        if row is None:
            return 0
        con.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ?", (tx_id,))
        if row["kind"] != "gasto" or not category_key:
            return 0
        cat = con.execute("SELECT id FROM categories WHERE key = ?", (category_key,)).fetchone()
        key = merchant_key(_text(row))
        if cat is None or not key:
            return 0
        con.execute(
            "INSERT INTO category_rules (pattern, category_id, source) VALUES (?, ?, 'manual')"
            " ON CONFLICT(pattern) DO UPDATE SET category_id = excluded.category_id, source = 'manual',"
            " origin = NULL, updated_at = datetime('now')", (key, cat["id"]))
        others = con.execute(
            "SELECT id, description, raw_description FROM transactions"
            " WHERE kind = 'gasto' AND id != ?"
            " AND ((category_id IS NULL AND (category_source IS NULL OR category_source != 'manual'))"
            "      OR category_source IN ('regla', 'claude', 'mcc', 'busqueda'))", (tx_id,)).fetchall()
        changed = 0
        for o in others:
            if merchant_key(_text(o)) != key:
                continue
            cur = con.execute(
                "UPDATE transactions SET category_id = ?, category_source = 'regla'"
                " WHERE id = ? AND (category_id IS NULL OR category_id != ?)", (cat["id"], o["id"], cat["id"]))
            changed += cur.rowcount
        if changed:
            con.execute("UPDATE category_rules SET hits = hits + ? WHERE pattern = ?", (changed, key))
        return changed


def mark_manual(tx_id: int) -> None:
    """Marca la categoría de un movimiento como elegida por el dueño (sin aprender regla)."""
    with db.connect() as con:
        con.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ?", (tx_id,))


# ───────────────────────── reglas para la pantalla ─────────────────────────

def rules() -> list[dict]:
    """Reglas guardadas (manuales y de Claude), las del dueño primero."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT r.id, r.pattern, r.source, r.origin, r.hits, r.updated_at, c.key AS category_key,"
            " c.name AS category_name, c.icon AS category_icon, c.color AS category_color"
            " FROM category_rules r JOIN categories c ON c.id = r.category_id"
            " ORDER BY CASE r.source WHEN 'manual' THEN 0 WHEN 'claude' THEN 1 ELSE 2 END, r.pattern").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["source_label"] = RULE_LABELS.get(d["origin"] if d["source"] == "claude" and d["origin"] else d["source"],
                                            d["source"])
        out.append(d)
    return out


def delete_rule(rule_id: int) -> bool:
    with db.connect() as con:
        return con.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,)).rowcount > 0
