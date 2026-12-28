import base64, hashlib, json, os, secrets, sys, time
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hucha_servidor import banco_api, sobre, swile_api          # noqa: E402
from hucha_servidor.acceso import mensaje                       # noqa: E402
from hucha_servidor.app import Servidor                         # noqa: E402

HOST = "umbrel.prueba.ts.net:8444"
APP_ID = "00000000-0000-4000-8000-000000000001"
b64 = lambda d: base64.b64encode(d).decode()                    # noqa: E731
_RSA = rsa.generate_private_key(65537, 2048).private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def publica(k):
    return k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


class IPhone:
    """Hace lo que hará la app: guarda las llaves, firma y abre los sobres."""

    def __init__(self, web, datos=None, maestra=None):
        self.web = web
        self.firma = ec.generate_private_key(ec.SECP256R1())
        self.datos = datos or ec.generate_private_key(ec.SECP256R1())
        self.maestra = maestra or secrets.token_bytes(32)

    def cabeceras(self, metodo, ruta, cuerpo=b"", fecha=None, nonce=None, llave=None):
        fecha, nonce = str(int(fecha or time.time())), nonce or secrets.token_urlsafe(16)
        f = (llave or self.firma).sign(mensaje(metodo, ruta, fecha, nonce, cuerpo), ec.ECDSA(hashes.SHA256()))
        return {"x-hucha-fecha": fecha, "x-hucha-nonce": nonce, "x-hucha-firma": f.hex(),
                "x-hucha-cuerpo": hashlib.sha256(cuerpo).hexdigest()}

    def pedir(self, metodo, ruta, obj=None, cuerpo=b"", **como):
        cuerpo = json.dumps(obj).encode() if obj is not None else cuerpo
        return self.web.request(metodo, ruta, content=cuerpo, headers=self.cabeceras(metodo, ruta, cuerpo, **como))

    def emparejar(self, codigo, **cambios):
        return self.pedir("POST", "/v1/emparejar", {
            "codigo": codigo, "firma": b64(publica(self.firma)), "datos": b64(publica(self.datos)),
            "maestra": b64(self.maestra), "recuperacion": b64(b"caja de recuperacion"), **cambios})

    def abrir(self):
        return self.pedir("POST", "/v1/abrir", {"maestra": b64(self.maestra)})

    def leer(self, desde=0):
        r = self.pedir("GET", f"/v1/cajas?desde={desde}&limite=1000").json()
        return [sobre.abrir(self.datos, c["ref"], base64.b64decode(c["sobre"])) for c in r["cajas"]]


class Banco:
    """Enable Banking y Swile de mentira, con datos inventados."""

    def __init__(self):
        self.hoy = date.today()
        self.movs = [self.mov("r1", 1, "12.34", "Tienda Uno"), self.mov("r2", 40, "1500.00", "Empresa", "CRDT"),
                     self.mov("", 2, "5.00", "Bar"), self.mov("", 2, "5.00", "Bar"),
                     self.mov("p1", 0, "9.99", "Cine", estado="PDNG")]
        self.saldo, self.fallo, self.pedidas, self.cabeceras = "100.10", None, [], []
        self.swile_ops = [self.op("operacion-1", 3, -1250), self.op("operacion-2", 5, 21000)]
        self.renovacion = "R" * 43
        self.vueltas = 0

    def mov(self, ref, hace, importe, nombre, sentido="DBIT", estado="BOOK"):
        d = (self.hoy - timedelta(days=hace)).isoformat()
        return {"entry_reference": ref or None, "transaction_amount": {"currency": "EUR", "amount": importe},
                "credit_debit_indicator": sentido, "status": estado, "booking_date": d, "value_date": d,
                "creditor" if sentido == "DBIT" else "debtor": {"name": nombre},
                "remittance_information": ["SECRETO-DEL-BANCO"]}

    def op(self, i, hace, cent):
        cant = {"value": cent, "currency": {"iso3": "EUR", "decimalPosition": 2}}
        return {"id": i, "date": (self.hoy - timedelta(days=hace)).isoformat() + "T12:00:00Z", "amount": cant,
                "name": "Restaurante", "type": "emission" if cent > 0 else "payment",
                "transactions": [{"status": "CAPTURED", "amount": cant, "wallet": {"type": "meal_voucher"}}]}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        ruta = r.url.path
        self.pedidas.append((r.method, ruta, dict(r.url.params)))
        self.cabeceras.append({k: v for k, v in r.headers.items() if k.startswith("psu-")})
        ok = lambda d: httpx.Response(200, json=d)              # noqa: E731
        if ruta == "/application":
            return ok({"active": True, "redirect_urls": [f"https://{HOST}/banco/vuelta"]})
        if ruta == "/aspsps":
            return ok({"aspsps": [{"name": "Banco Prueba", "country": "FR", "required_psu_headers": ["Psu-Ip-Address"]},
                                  {"name": "Otro Banco", "country": "FR"}]})
        if ruta == "/auth":
            self.estado = json.loads(r.content)["state"]
            return ok({"url": "https://banco.example/permiso"})
        if ruta == "/sessions":
            self.vueltas += 1
            return ok({"session_id": f"sesion-SECRETA-{self.vueltas}", "access": {"valid_until": "2027-06-01T00:00:00+00:00"},
                       "accounts": [{"uid": f"uid-{self.vueltas}", "identification_hash": "hash-de-la-cuenta",
                                     "name": "Persona Inventada", "currency": "EUR", "cash_account_type": "CACC",
                                     "account_id": {"iban": "FR7600000000000000000001234"}}]})
        if ruta.startswith("/sessions/"):
            return ok({"message": "OK"})
        if ruta.startswith("/accounts/") and self.fallo:
            return httpx.Response(self.fallo[0], json={"error": self.fallo[1]})
        if ruta.endswith("/balances"):
            return ok({"balances": [{"balance_type": "ITAV", "balance_amount": {"currency": "EUR", "amount": self.saldo}}]})
        if ruta.endswith("/transactions"):
            return ok({"transactions": self.movs, "continuation_key": None})
        if ruta == "/oauth/token":
            if json.loads(r.content)["refresh_token"] != self.renovacion:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.renovacion = secrets.token_hex(20)
            return ok({"access_token": "A" * 40, "refresh_token": self.renovacion, "expires_in": 1800})
        if ruta.endswith("/get-wallets"):
            return ok({"wallets": [{"id": "w", "type": "meal_voucher", "label": "Comida",
                                    "balance": {"value": 8750, "currency": {"iso3": "EUR", "decimalPosition": 2}}}]})
        if ruta.endswith("/list-user-operations"):
            return ok({"items": self.swile_ops, "hasMore": False})
        return httpx.Response(404, json={})


@pytest.fixture
def banco():
    b = Banco()
    t = httpx.MockTransport(b)
    banco_api.set_transport(t); swile_api.set_transport(t)
    yield b
    banco_api.set_transport(None); swile_api.set_transport(None)


@pytest.fixture
def servidor(tmp_path):
    s = Servidor(tmp_path, solo=False)
    yield s
    s.almacen.cerrar()


@pytest.fixture
def web(servidor):
    return TestClient(servidor.web(), base_url=f"https://{HOST}", raise_server_exceptions=False)


@pytest.fixture
def movil(servidor, web):
    m = IPhone(web)
    assert m.emparejar(servidor.acceso.codigo_nuevo()).status_code == 200
    return m


@pytest.fixture
def conectado(movil, banco):
    assert movil.pedir("PUT", "/v1/bancos/credencial", {"app_id": APP_ID, "pem": _RSA}).json()["vuelta_registrada"]
    dar_permiso(movil, banco)
    return movil


def dar_permiso(movil, banco):
    assert movil.pedir("POST", "/v1/bancos", {"banco": "Banco Prueba", "pais": "FR"}).json()["url"].startswith("https")
    r = movil.web.get(f"/banco/vuelta?code=CODIGO&state={banco.estado}")
    assert r.status_code == 200 and "Banco conectado" in r.text
