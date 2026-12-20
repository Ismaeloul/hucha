"""Swile de mentira para los tests (httpx.MockTransport) y utilidades comunes.

Las respuestas siguen las formas de docs/swile-notas.md (lo observado en la web) y, para el
inicio de sesión con contraseña, las del informe de proyectos públicos. Todo es inventado.
Nada sale a la red. Este fichero no tiene tests propios.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

EMAIL = "persona@example.com"
PASSWORD = "Contrasena-De-Mentira-77"
CODE = "424242"
PASTED = "rtpegado0000000000000000000000000000000000A"      # 43 caracteres, como lunchr:rt
MEAL_ID = "11111111-aaaa-4bbb-8ccc-000000000001"
GIFT_ID = "22222222-aaaa-4bbb-8ccc-000000000002"
EUR = {"iso3": "EUR", "symbol": "€", "decimalPosition": 2}


def days_ago(n: int, hour: int = 12) -> str:
    """Fecha ISO con zona, como las de Swile, a mediodía (así el día no baila con la zona horaria)."""
    d = date.today() - timedelta(days=n)
    return datetime(d.year, d.month, d.day, hour, 30, tzinfo=timezone.utc).isoformat()


def day(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def money(cents) -> dict:
    return {"value": cents, "currency": dict(EUR)}


def part(cents, status="CAPTURED", wallet="meal_voucher", kind="ORIGIN", **extra) -> dict:
    """Una parte de una operación. wallet: 'meal_voucher' | 'gift' | 'card'."""
    if wallet == "card":
        base = {"paymentMethod": "CreditCard", "wallet": None}
    else:
        base = {"paymentMethod": "Wallets::MealVoucherWallet" if wallet == "meal_voucher" else "Wallets::GiftWallet",
                "wallet": {"uuid": MEAL_ID if wallet == "meal_voucher" else GIFT_ID, "type": wallet, "label": "x"}}
    return {"id": f"p-{abs(hash((cents, status, wallet))) % 10**8}", "amount": money(cents), "status": status,
            "type": kind, "refundedAmount": 0, "strikethrough": status == "DECLINED", "visible": True, **base, **extra}


def op(op_id: str, n_days: int, cents: int | None = None, name: str = "Boulangerie Inventada",
       parts: list[dict] | None = None, type_: str = "Operations::Merchant", display: str = "Payment",
       icon: str = "bakery") -> dict:
    parts = parts if parts is not None else [part(cents)]
    total = sum(p["amount"]["value"] for p in parts if isinstance(p["amount"]["value"], (int, float)))
    return {"id": f"0p{op_id:0>10}-aaaa-4bbb-8ccc-00000000".replace(" ", "0")[:36], "date": days_ago(n_days), "name": name,
            "type": type_, "displayType": display, "amount": money(total),
            "mainPaymentMethod": "Wallets::MealVoucherWallet", "isVisible": True,
            "smallIcon": {"category": icon}, "transactions": parts}


def emission(op_id: str, n_days: int, cents: int = 21000) -> dict:
    return op(op_id, n_days, name="Titres-resto du mois", parts=[part(cents, "VALIDATED", kind="TOPUP")],
              type_="Operations::Emission", display="Credit", icon="emission")


def wallet(cents=9413, kind="meal_voucher", wid=MEAL_ID, archived=None, activated=True, currency=None) -> dict:
    return {"id": wid, "type": kind, "walletDisplayType": kind, "label": "Titres-resto",
            "balance": {"value": cents, "currency": dict(EUR) if currency is None else currency},
            "authorizableBalance": money(cents), "dailyAvailableBalance": money(2500),
            "archivedAt": archived, "isActivated": activated}


class FakeSwile:
    """Contesta como la interfaz privada de Swile. Apunta todas las peticiones en `calls`."""

    HOSTS = {"directory.swile.co", "employee-bff-api.swile.co"}

    def __init__(self):
        self.calls: list[dict] = []
        self.refresh_valid: set[str] = {PASTED}
        self.access_valid: set[str] = set()
        self.counter = 0
        self.issued: set[str] = set()
        self.need_code = True
        self.channels = ["sms", "whatsapp", "rcs", "email"]
        self.requested_channels: list[str] = []
        self.wallets: list[dict] = [wallet(), wallet(5000, "gift", GIFT_ID)]
        self.operations: list[dict] = []
        self.raw: dict[str, httpx.Response | None] = {}     # 'token' | 'wallets' | 'operations' -> respuesta fija
        self.fail: dict[str, list[httpx.Response]] = {}     # cola de respuestas de fallo por tipo
        self.raise_timeout = False
        self.revoke_access_once = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def of(self, kind: str) -> list[dict]:
        return [c for c in self.calls if c["kind"] == kind]

    def secrets(self) -> set[str]:
        """Todo lo que no debe aparecer en ninguna página ni registro."""
        return {PASTED, PASSWORD, CODE} | self.refresh_valid | self.access_valid | self.issued | \
            {c["body"].get("refresh_token") for c in self.of("token") if c["body"].get("refresh_token")}

    def _issue(self) -> httpx.Response:
        self.counter += 1
        access = f"acceso{self.counter:04d}.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.bbbbbbbbbbbbbbbb"
        refresh = f"rtnuevo{self.counter:04d}00000000000000000000000000000000"
        self.access_valid.add(access)
        self.issued |= {access, refresh}
        self.refresh_valid.add(refresh)
        return httpx.Response(200, json={"access_token": access, "token_type": "Bearer", "expires_in": 1800,
                                         "refresh_token": refresh, "scope": "public", "created_at": 1})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.raise_timeout:
            raise httpx.ReadTimeout("lento", request=request)
        assert request.url.scheme == "https" and request.url.host in self.HOSTS, request.url
        path = request.url.path
        kind = {"/oauth/token": "token", "/api/wallets/get-wallets": "wallets",
                "/api/operations/list-user-operations": "operations"}.get(path, "otro")
        body = json.loads(request.content) if request.content else {}
        self.calls.append({"kind": kind, "method": request.method, "body": body,
                           "params": dict(request.url.params),
                           "headers": {k.lower(): v for k, v in request.headers.items()}})
        queue = self.fail.get(kind)
        if queue:
            return queue.pop(0)
        fixed = self.raw.get(kind)
        if callable(fixed):                    # una respuesta nueva cada vez (solo se pueden leer una vez)
            fixed = fixed()
        if fixed is not None:
            return fixed
        if kind == "token":
            assert request.method == "POST" and request.url.host == "directory.swile.co"
            if body.get("client_id") != "533bf5c8dbd05ef18fd01e2bbbab3d7f69e3511dd08402862b5de63b9a238923":
                return httpx.Response(400, json={"error": "invalid_grant"})
            if body.get("grant_type") == "refresh_token":
                token = body.get("refresh_token")
                if token not in self.refresh_valid:
                    return httpx.Response(400, json={"error": "invalid_grant", "error_description": "revoked"})
                self.refresh_valid.discard(token)      # aquí el antiguo deja de valer: obliga a guardar el nuevo
                return self._issue()
            if body.get("grant_type") == "password":
                if body.get("username") != EMAIL or body.get("password") != PASSWORD:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                if self.need_code and "authentication_code" not in body:
                    if body.get("secondary_factor"):
                        self.requested_channels.append(body["secondary_factor"])
                    return httpx.Response(400, json={"error": "missing_authentication_code",
                                                     "channels": self.channels})
                if self.need_code and body.get("authentication_code") != CODE:
                    return httpx.Response(400, json={"error": "invalid_authentication_code"})
                return self._issue()
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        assert request.method == "GET" and request.url.host == "employee-bff-api.swile.co"
        if request.headers.get("x-api-version") != "0":
            return httpx.Response(404, text="Cannot GET " + path)
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        if self.revoke_access_once:
            self.revoke_access_once = False
            self.access_valid.clear()
        if bearer not in self.access_valid:
            return httpx.Response(401, json={"message": "Unauthorized"})
        if kind == "wallets":
            return httpx.Response(200, json={"wallets": self.wallets, "claimableWallet": None,
                                             "hasClaimableWallet": False})
        if kind == "operations":
            per = int(request.url.params.get("per", "20"))
            before = request.url.params.get("before")
            rows = sorted(self.operations, key=lambda o: o["date"], reverse=True)
            if before:
                rows = [o for o in rows if o["date"] < before]
            page, rest = rows[:per], rows[per:]
            return httpx.Response(200, json={"items": page, "itemsCount": len(page), "hasMore": bool(rest),
                                             "nextCursor": page[-1]["date"] if page and rest else None})
        return httpx.Response(404, text="Cannot GET " + path)


HTML = "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge</body></html>"


def html_response(status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=HTML, headers={"content-type": "text/html; charset=utf-8"})


@pytest.fixture()
def sw(empty_db, monkeypatch):
    """Hucha vacía (sin datos de ejemplo) con el Swile falso puesto y sin pausas entre páginas."""
    from app import swile, swile_sync
    from app.routes import swile as swile_routes
    fake = FakeSwile()
    swile.set_transport(fake.transport())
    monkeypatch.setattr(swile_sync, "PAGE_PAUSE", 0)
    swile_routes.clear_tickets()
    yield fake
    swile.set_transport(None)
    swile_routes.clear_tickets()


@pytest.fixture()
def web(sw):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def link(sw_fake=None):
    """Conecta por la forma 1 (token pegado) sin pasar por la web. No sincroniza."""
    from app import swile_sync
    swile_sync.connect_with_refresh_token(PASTED)


def txs(pending=None) -> list[dict]:
    from app import db
    sql = ("SELECT t.*, c.key AS category FROM transactions t JOIN accounts a ON a.id = t.account_id"
           " LEFT JOIN categories c ON c.id = t.category_id WHERE a.key = 'swile'")
    if pending is not None:
        sql += f" AND t.pending = {1 if pending else 0}"
    with db.connect() as con:
        return [dict(r) for r in con.execute(sql + " ORDER BY t.date, t.id")]


def balance() -> int:
    from app import repo
    return repo.account("swile")["balance_cents"]
