"""De lo que contesta el banco a la ficha que se cierra para el iPhone. Funciones puras.

El servidor no decide qué ES un movimiento (gasto, reembolso, traspaso): eso lo hace la app. Aquí
solo se queda con los campos que hacen falta, en una forma que no cambia de un día para otro.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .sobre import Maestra

ASENTADO, PENDIENTE = {"BOOK"}, {"PDNG"}


def limpio(valor: Any, largo: int = 200) -> str:
    return " ".join(str(valor or "").split())[:largo]


def dia(valor: Any) -> str | None:
    texto = str(valor or "")[:10]
    if not re.fullmatch(r"20\d\d-\d\d-\d\d", texto):
        return None
    try:
        return date.fromisoformat(texto).isoformat()
    except ValueError:
        return None


def dinero(importe: Any) -> tuple[str, str] | None:
    """(importe decimal en texto, moneda) o None. En texto para no perder céntimos por el camino."""
    if not isinstance(importe, dict):
        return None
    try:
        valor = Decimal(str(importe.get("amount")))
    except InvalidOperation:
        return None
    moneda = limpio(importe.get("currency"), 3).upper() or "EUR"
    return (format(valor, "f"), moneda) if valor.is_finite() and abs(valor) < 10 ** 10 else None


def centimos(valor: str, moneda: str) -> int | None:
    """Céntimos enteros si son euros exactos; None en otra moneda."""
    if moneda != "EUR":
        return None
    total = Decimal(valor) * 100
    return int(total) if total == total.to_integral_value() else None


def ficha(crudo: dict) -> tuple[dict | None, bool]:
    """(ficha, pendiente). None si no llegó a ser un movimiento o le falta lo esencial."""
    estado = str(crudo.get("status") or "BOOK").strip().upper()
    sentido = str(crudo.get("credit_debit_indicator") or "").strip().upper()
    cantidad = dinero(crudo.get("transaction_amount"))
    fecha = dia(crudo.get("booking_date")) or dia(crudo.get("value_date")) or dia(crudo.get("transaction_date"))
    if estado not in ASENTADO | PENDIENTE or sentido not in ("DBIT", "CRDT") or cantidad is None or fecha is None:
        return None, False
    valor = cantidad[0].lstrip("-")
    if Decimal(valor) == 0:
        return None, False
    if sentido == "DBIT":
        valor = "-" + valor
    parte = crudo.get("creditor" if sentido == "DBIT" else "debtor")
    textos = crudo.get("remittance_information")
    textos = textos if isinstance(textos, list) else [textos]
    codigo = crudo.get("bank_transaction_code")
    codigo = codigo if isinstance(codigo, dict) else {}
    mcc = limpio(crudo.get("merchant_category_code"), 4)
    return {
        "fecha": fecha, "valor": dia(crudo.get("value_date")), "compra": dia(crudo.get("transaction_date")),
        "importe": valor, "moneda": cantidad[1], "centimos": centimos(valor, cantidad[1]),
        "nombre": limpio(parte.get("name")) if isinstance(parte, dict) else "",
        "textos": [t for t in (limpio(x) for x in textos[:10]) if t],
        "codigo": limpio(" ".join(str(codigo.get(k) or "") for k in ("code", "sub_code", "description")), 80),
        "mcc": mcc if re.fullmatch(r"\d{4}", mcc) else "",
        "banco_ref": limpio(crudo.get("entry_reference"), 200),
    }, estado in PENDIENTE


def poner_ids(filas: list[dict], cuenta: str, maestra: Maestra) -> None:
    """Un id que no cambia al volver a leer el movimiento. La referencia del banco no basta: puede
    repetirla en otro movimiento, y el nuevo borraría al viejo. Por eso van también el día y el
    importe. Dos iguales el mismo día se distinguen por su número de orden (un día se lee siempre
    entero). A cambio, si el banco corrige el día o el importe de uno asentado, llega como otro."""
    vistos: Counter = Counter()
    for f in filas:
        base = (f["fecha"], f["importe"], f["moneda"],
                *(("ref", f["banco_ref"]) if f["banco_ref"] else ("sin", f["nombre"], *f["textos"])))
        vistos[base] += 1
        f["id"] = maestra.ref("movimiento", cuenta, *base, str(vistos[base]))


def saldos(crudos: list[dict]) -> list[dict]:
    salida = []
    for s in crudos:
        cantidad = dinero(s.get("balance_amount"))
        if cantidad:
            salida.append({"tipo": limpio(s.get("balance_type"), 8), "importe": cantidad[0], "moneda": cantidad[1],
                           "centimos": centimos(*cantidad), "fecha": dia(s.get("reference_date"))})
    return salida
