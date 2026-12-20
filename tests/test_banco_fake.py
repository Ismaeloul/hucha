"""Enable Banking de mentira para los tests del banco (httpx.MockTransport) y utilidades comunes.

Los datos son inventados y siguen docs/enable-banking-notas.md. Nada sale a la red.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

APP_ID = "0f4c2e9a-1b3d-4c5e-8f70-123456789abc"
BANK_URL = "https://banco.example/autorizar?sesion=abc"
_key_cache: dict = {}


def rsa_key() -> tuple[bytes, object]:
    """(PEM de una clave privada RSA de pruebas, su clave pública). Se genera una vez por sesión."""
    if not _key_cache:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        _key_cache["pem"] = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                              serialization.NoEncryption())
        _key_cache["public"] = key.public_key()
    return _key_cache["pem"], _key_cache["public"]



def days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def tx(ref: str | None, amount: str, day: str, debit: bool = True, name: str = "", remit: list[str] | None = None,
       status: str = "BOOK", currency: str = "EUR", code: str = "") -> dict:
    row = {
        "transaction_amount": {"currency": currency, "amount": amount},
        "credit_debit_indicator": "DBIT" if debit else "CRDT",
        "status": status,
        "booking_date": day if status == "BOOK" else None,
        "value_date": day,
        "remittance_information": remit or [],
    }
    if ref is not None:
        row["entry_reference"] = ref
    if name:
        row["creditor" if debit else "debtor"] = {"name": name}
    if code:                                         # tipo de operación según el banco («CARD_REFUND»…)
        row["bank_transaction_code"] = {"code": code}
    return row


def account(uid: str, ident: str, name: str, kind: str = "CACC", iban: str = "FR7612345678901234567890189",
            currency: str = "EUR", product: str = "") -> dict:
    return {"uid": uid, "identification_hash": ident, "name": name, "cash_account_type": kind,
            "account_id": {"iban": iban}, "currency": currency, "product": product}


class FakeBank:
    """Contesta como la API. Apunta todas las peticiones en `calls`."""

    def __init__(self):
        self.calls: list[dict] = []
        self.application = {"name": "Hucha de pruebas", "environment": "PRODUCTION", "active": True,
                            "kid": APP_ID, "redirect_urls": ["http://testserver/banco/callback"],
                            "countries": ["FR"]}
        self.aspsps = {
            "FR": [
                {"name": "BNP Paribas", "country": "FR", "maximum_consent_validity": 15552000,
                 "required_psu_headers": []},
                {"name": "BoursoBank", "country": "FR", "maximum_consent_validity": 15552000,
                 "required_psu_headers": ["Psu-Ip-Address"]},
                {"name": "Revolut", "country": "FR", "maximum_consent_validity": 7776000,
                 "required_psu_headers": ["Psu-Ip-Address", "Psu-User-Agent"], "beta": True},
            ],
            "LT": [{"name": "Revolut", "country": "LT", "maximum_consent_validity": 7776000,
                    "required_psu_headers": []}],
        }
        self.codes: dict[str, dict] = {}            # código de autorización -> respuesta de POST /sessions
        self.balances: dict[str, list[dict]] = {}   # uid -> saldos
        self.transactions: dict[str, list[dict]] = {}
        self.page_size = 0                          # 0 = todo en una página
        self.empty_first_page = False               # una página vacía con clave antes de los datos
        self.endless = False                        # siempre devuelve otra clave
        self.fail: dict[str, list[tuple[int, str]]] = {}   # 'balances' | 'transactions' | 'auth' | ... -> cola de errores
        self.deleted: list[str] = []
        self.raise_timeout = False

    # utilidades para los tests
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def of(self, kind: str) -> list[dict]:
        return [c for c in self.calls if c["kind"] == kind]

    def tokens(self) -> list[str]:
        return [c["authorization"].split(" ", 1)[1] for c in self.calls]

    def set_balance(self, uid: str, amount: str, kind: str = "ITAV") -> None:
        self.balances[uid] = [{"balance_type": "CLBD", "balance_amount": {"currency": "EUR", "amount": "1.00"}},
                              {"balance_type": kind, "balance_amount": {"currency": "EUR", "amount": amount}}]

    def _error(self, status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"message": "x", "code": status, "error": code})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.raise_timeout:
            raise httpx.ReadTimeout("lento", request=request)
        path = request.url.path
        parts = path.strip("/").split("/")
        kind = parts[-1] if parts[0] == "accounts" else parts[0]
        if request.method == "DELETE":
            kind = "delete_session"
        elif parts[0] == "sessions" and request.method == "GET":
            kind = "get_session"
        body = json.loads(request.content) if request.content else None
        self.calls.append({"kind": kind, "method": request.method, "path": path,
                           "params": dict(request.url.params), "body": body,
                           "authorization": request.headers.get("authorization", ""),
                           "headers": {k.lower(): v for k, v in request.headers.items()}})
        assert request.url.host == "api.enablebanking.com" and request.url.scheme == "https"
        queue = self.fail.get(kind)
        if queue:
            return self._error(*queue.pop(0))
        if kind == "application":
            return httpx.Response(200, json=self.application)
        if kind == "aspsps":
            return httpx.Response(200, json={"aspsps": self.aspsps.get(request.url.params.get("country"), [])})
        if kind == "auth":
            return httpx.Response(200, json={"url": BANK_URL, "authorization_id": "aut-1", "psu_id_hash": "h"})
        if kind == "sessions":
            session = self.codes.pop(body.get("code"), None)
            if session is None:
                return self._error(422, "WRONG_AUTHORIZATION_CODE")
            return httpx.Response(200, json=session)
        if kind == "delete_session":
            self.deleted.append(parts[1])
            return httpx.Response(200, json={"message": "OK"})
        if kind == "get_session":
            return httpx.Response(200, json={"status": "AUTHORIZED"})
        uid = parts[1]
        if kind == "balances":
            return httpx.Response(200, json={"balances": self.balances.get(uid, [])})
        if kind == "transactions":
            params = request.url.params
            rows = list(self.transactions.get(uid, []))
            start, end = params.get("date_from"), params.get("date_to")
            if params.get("strategy") == "longest":
                end = None
            rows = [r for r in rows if (not start or r["value_date"] >= start) and (not end or r["value_date"] <= end)]
            key = params.get("continuation_key")
            if self.endless:
                return httpx.Response(200, json={"transactions": rows[:1], "continuation_key": f"k{len(self.calls)}"})
            if self.empty_first_page and not key:
                return httpx.Response(200, json={"transactions": [], "continuation_key": "p0"})
            if not self.page_size:
                return httpx.Response(200, json={"transactions": rows, "continuation_key": None})
            offset = int(key[1:]) if key else 0
            nxt = offset + self.page_size
            return httpx.Response(200, json={"transactions": rows[offset:nxt],
                                             "continuation_key": f"p{nxt}" if nxt < len(rows) else None})
        return self._error(404, "NOT_FOUND")


def session_response(session_id: str, accounts: list[dict], days: int = 180) -> dict:
    until = datetime.now(timezone.utc) + timedelta(days=days)
    return {"session_id": session_id, "accounts": accounts, "aspsp": {"name": "x", "country": "FR"},
            "psu_type": "personal", "access": {"valid_until": until.isoformat()}}


@pytest.fixture()
def eb(empty_db):
    """Hucha vacía (sin datos de ejemplo) con la aplicación de Enable Banking configurada y la API falsa puesta."""
    from app import banking, repo
    pem, _ = rsa_key()
    banking.save_pem(pem)
    repo.set_setting("eb_app_id", APP_ID)
    bank = FakeBank()
    banking.set_transport(bank.transport())
    yield bank
    banking.set_transport(None)


@pytest.fixture()
def web(eb):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


BOURSO = account("uid-bourso-1", "hashbourso0000001aaaa", "Compte bancaire", "CACC", "FR7612345678901234567894321")
LEP = account("uid-lep-1", "hashlep0000000001bbbb", "LEP", "SVGS", "FR7612345678901234567895555")
LIVRET = account("uid-livret-1", "hashlivret0000001cccc", "Livret A", "SVGS", "FR7612345678901234567896666")
REVOLUT = account("uid-revolut-1", "hashrevolut000001dddd", "Main", "CACC", "LT121000011101001000")


def connect(web, eb, key: str = "boursobank", accounts: list[dict] | None = None, mapping: dict | None = None,
            session_id: str | None = None, code: str | None = None):
    """Recorre la conexión entera (elegir banco, vuelta, reparto de cuentas). Devuelve la respuesta del POST final."""
    from app import bank_sync
    accounts = accounts if accounts is not None else ([BOURSO] if key == "boursobank" else [REVOLUT])
    name = "BoursoBank" if key == "boursobank" else "Revolut"
    r = web.post(f"/banco/conectar/{key}", data={"aspsp": name, "pais": "FR"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == BANK_URL, r.text[-800:]
    state = eb.of("auth")[-1]["body"]["state"]
    code = code or f"codigo-{key}-{len(eb.calls)}"
    eb.codes[code] = session_response(session_id or f"sesion-{key}-{len(eb.calls)}", accounts)
    r = web.get("/banco/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/banco/cuentas/{key}"), r.text[-800:]
    rows = bank_sync.bank_accounts(key)
    if mapping is None:
        suggested = bank_sync.suggest_mapping(key, rows)
        data = {f"cuenta_{a['id']}": suggested[a["id"]] or "" for a in rows}
    else:
        data = {f"cuenta_{a['id']}": mapping.get(a["uid"], "") for a in rows}
    return web.post(f"/banco/cuentas/{key}", data=data, follow_redirects=False)


def balance(key: str) -> int:
    from app import repo
    return repo.account(key)["balance_cents"]


def rows(key: str | None = None) -> list[dict]:
    from app import repo
    return repo.transactions(account=key)
