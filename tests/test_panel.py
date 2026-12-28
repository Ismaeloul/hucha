"""El panel de control: quién entra, qué enseña y qué no."""
import base64
import hashlib
import json
import secrets
import time

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.testclient import TestClient

from conftest import APP_ID, HOST, IPhone, _RSA, dar_permiso
from hucha_servidor.app import Servidor
from hucha_servidor.panel import b64url

CLAVE = "una contraseña de prueba"
des = lambda t: base64.urlsafe_b64decode(t + "==")                # noqa: E731


class Llavero:
    """Una passkey de mentira que firma como las de verdad."""

    def __init__(self, sitio=HOST):
        self.sitio, self.k, self.id, self.cuenta = sitio, ec.generate_private_key(ec.SECP256R1()), secrets.token_bytes(16), 0

    def _datos(self, tipo, reto, sitio, banderas, extra=b""):
        cliente = json.dumps({"type": tipo, "challenge": reto, "origin": f"https://{sitio or self.sitio}"}).encode()
        rp = hashlib.sha256((sitio or self.sitio).split(":")[0].encode()).digest()
        return cliente, rp + bytes([banderas]) + self.cuenta.to_bytes(4, "big") + extra

    def crear(self, o, sitio=None, banderas=0x45):
        n = self.k.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        cliente, datos = self._datos("webauthn.create", o["challenge"], sitio, banderas,
                                     bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose)
        return {"id": b64url(self.id), "rawId": b64url(self.id), "type": "public-key", "response": {
            "clientDataJSON": b64url(cliente),
            "attestationObject": b64url(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": datos}))}}

    def usar(self, o, sitio=None, banderas=0x05):
        cliente, datos = self._datos("webauthn.get", o["challenge"], sitio, banderas)
        firma = self.k.sign(datos + hashlib.sha256(cliente).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64url(self.id), "rawId": b64url(self.id), "type": "public-key", "response": {
            "clientDataJSON": b64url(cliente), "authenticatorData": b64url(datos), "signature": b64url(firma)}}


class Navegador:
    def __init__(self, web):
        self.web, self.llavero, self.sesion = web, Llavero(), None

    def pedir(self, metodo, camino, obj=None, **cab):
        if self.sesion:
            cab["authorization"] = f"Bearer {self.sesion}"
        return self.web.request(metodo, f"/panel/api/{camino}", content=json.dumps(obj) if obj is not None else b"",
                                headers={k.replace("_", "-"): v for k, v in cab.items()})

    def crear(self, codigo, clave=CLAVE, **como):
        o = self.pedir("POST", "empezar", {"codigo": codigo})
        if o.status_code != 200:
            return o
        r = self.pedir("POST", "crear", {"codigo": codigo, "clave": clave, "nombre": "Mac", "credencial": self.llavero.crear(o.json(), **como)})
        self.sesion = r.json().get("sesion")
        return r

    def entrar(self, clave=CLAVE, llavero=None, **como):
        o = self.pedir("POST", "reto").json()
        r = self.pedir("POST", "entrar", {"clave": clave, "credencial": (llavero or self.llavero).usar(o, **como)})
        if r.status_code == 200:
            self.sesion = r.json()["sesion"]
        return r

    def estado(self):
        return self.pedir("GET", "estado").json()


@pytest.fixture
def nav(servidor, web):
    n = Navegador(web)
    assert n.crear(servidor.panel.codigo_nuevo()).status_code == 200
    return n


def adelantar(servidor, segundos):
    antes = servidor.panel.reloj
    servidor.panel.reloj = lambda: antes() + segundos


# ── qué hay sin entrar ──
CERRADAS = {("GET", "estado"), ("POST", "salir"), ("POST", "salir-todas"), ("POST", "confirmar/reto"), ("POST", "confirmar"),
            ("POST", "sincronizar"), ("POST", "cerrar"), ("PUT", "credencial"), ("GET", "bancos"), ("POST", "bancos"),
            ("DELETE", "bancos/x"), ("DELETE", "swile"), ("POST", "iphone/codigo"), ("DELETE", "iphone"),
            ("POST", "llaves/reto"), ("POST", "llaves"), ("DELETE", "llaves/x"), ("PUT", "clave")}
SIN_PASSKEY = {("GET", "estado"), ("POST", "salir"), ("POST", "salir-todas"), ("POST", "confirmar/reto"), ("POST", "confirmar"),
               ("POST", "sincronizar"), ("POST", "cerrar"), ("GET", "bancos")}


def test_estan_todas(servidor):
    abiertas = {"inicio", "empezar", "crear", "reto", "entrar"}
    hay = {(m, r.path[len("/panel/api/"):].replace("{id}", "x")) for r in servidor.web().routes if r.path.startswith("/panel/api/")
           for m in r.methods - {"HEAD"}}
    assert {(m, c) for m, c in hay if c not in abiertas} == CERRADAS


@pytest.mark.parametrize("metodo,camino", sorted(CERRADAS))
def test_sin_sesion_no_se_entra(nav, metodo, camino):
    nav.sesion = None
    assert nav.pedir(metodo, camino).json() == {"error": "SESION"}
    nav.sesion = "inventada"
    assert nav.pedir(metodo, camino).status_code == 401


@pytest.mark.parametrize("metodo,camino", sorted(CERRADAS - SIN_PASSKEY))
def test_lo_delicado_vuelve_a_pedir_la_passkey(servidor, nav, metodo, camino):
    adelantar(servidor, 6 * 60)
    assert nav.pedir(metodo, camino).json() == {"error": "CONFIRMA"}


def test_confirmar(servidor, nav):
    adelantar(servidor, 6 * 60)
    mala = Llavero().usar(nav.pedir("POST", "confirmar/reto").json())
    assert nav.pedir("POST", "confirmar", {"credencial": mala}).json() == {"error": "PASSKEY"}
    assert nav.pedir("POST", "iphone/codigo").json() == {"error": "CONFIRMA"}
    buena = nav.llavero.usar(nav.pedir("POST", "confirmar/reto").json())
    assert nav.pedir("POST", "confirmar", {"credencial": buena}).status_code == 200
    assert nav.pedir("POST", "iphone/codigo").status_code == 200


def test_el_iphone_y_el_panel_no_se_mezclan(movil, nav):
    assert movil.pedir("GET", "/panel/api/estado").json() == {"error": "SESION"}
    r = movil.web.get("/v1/estado", headers={"authorization": f"Bearer {nav.sesion}"})
    assert r.json() == {"error": "FIRMA"}


# ── crearlo ──
def test_hace_falta_el_codigo_y_solo_se_crea_una_vez(servidor, web):
    n = Navegador(web)
    assert n.crear("AAAAA-AAAAA-AAAAA-AAAAA").json() == {"error": "CODIGO"}
    assert n.pedir("POST", "reto").json() == {"error": "SIN_PANEL"}
    codigo = servidor.panel.codigo_nuevo()
    assert n.crear(codigo, clave="corta").json() == {"error": "CLAVE_CORTA"}
    assert n.crear(codigo, clave="aaaaaaaaaaaaaaa").json() == {"error": "CLAVE_CORTA"}
    assert n.crear(codigo, clave=codigo).json() == {"error": "CLAVE_CODIGO"}
    assert n.crear(codigo).status_code == 200
    assert Navegador(web).crear(codigo).json() == {"error": "YA_HAY_PANEL"}


def test_codigo_que_ensena_umbrel(tmp_path):
    with pytest.raises(ValueError):
        Servidor(tmp_path / "a", codigo_panel="corto")
    s = Servidor(tmp_path / "b", solo=False, codigo_panel="0123456789abcdef0123")
    n = Navegador(TestClient(s.web(), base_url=f"https://{HOST}"))
    assert n.pedir("GET", "inicio").json()["umbrel"] is True
    assert n.crear("0123456789abcdef0123").status_code == 200
    nuevo = s.panel.borrar()                       # si se rehace, el de Umbrel ya no sirve
    assert Navegador(n.web).crear("0123456789abcdef0123").json() == {"error": "CODIGO"}
    assert Navegador(n.web).crear(nuevo).status_code == 200
    s.almacen.cerrar()


@pytest.mark.parametrize("como", [{"sitio": "umbrel.prueba.ts.net:9999"}, {"sitio": "umbrel.prueba.ts.net"}, {"sitio": "otro.prueba.ts.net:8444"},
                                  {"banderas": 0x41}])
def test_passkey_de_otra_app_de_otra_direccion_o_sin_huella(servidor, web, nav, como):
    otra = {**como, **({"banderas": 0x01} if "banderas" in como else {})}
    assert nav.entrar(**otra).json() == {"error": "PASSKEY"}
    codigo = servidor.panel.borrar()
    assert Navegador(web).crear(codigo, **como).json() == {"error": "PASSKEY"}


# ── entrar ──
def test_hacen_falta_las_dos_cosas(nav):
    assert nav.entrar().status_code == 200
    assert nav.entrar(clave="otra contraseña").json() == {"error": "CLAVE"}
    assert nav.entrar(llavero=Llavero()).json() == {"error": "PASSKEY"}
    for cuerpo in ({"clave": CLAVE}, {"clave": CLAVE, "credencial": {}}, {"clave": CLAVE, "credencial": {"id": 5, "response": []}}):
        assert nav.pedir("POST", "entrar", cuerpo).status_code in (401, 422)


def test_sin_passkey_no_se_sabe_si_la_clave_es_buena(nav, servidor, monkeypatch):
    monkeypatch.setattr(servidor.panel, "_comprobar_clave", lambda c: pytest.fail("no debía mirarla"))
    assert nav.entrar(llavero=Llavero()).json() == {"error": "PASSKEY"}


def test_un_reto_vale_una_vez_y_para_lo_suyo(nav, servidor):
    c = nav.llavero.usar(nav.pedir("POST", "reto").json())
    assert nav.pedir("POST", "entrar", {"clave": CLAVE, "credencial": c}).status_code == 200
    assert nav.pedir("POST", "entrar", {"clave": CLAVE, "credencial": c}).json() == {"error": "PASSKEY"}
    c = nav.llavero.usar(nav.pedir("POST", "confirmar/reto").json())
    assert nav.pedir("POST", "entrar", {"clave": CLAVE, "credencial": c}).json() == {"error": "PASSKEY"}
    c = nav.llavero.usar(nav.pedir("POST", "reto").json())
    adelantar(servidor, 6 * 60)
    assert nav.pedir("POST", "entrar", {"clave": CLAVE, "credencial": c}).json() == {"error": "PASSKEY"}


def test_cinco_fallos_y_a_esperar(nav, servidor):
    for _ in range(5):
        assert nav.entrar(clave="no es esta, no").json() == {"error": "CLAVE"}
    assert nav.entrar().json() == {"error": "ESPERA"}
    adelantar(servidor, 5 * 60 + 1)
    assert nav.entrar().status_code == 200


def test_la_sesion_se_acaba(nav, servidor):
    for _ in range(3):
        adelantar(servidor, 14 * 60)
        assert nav.pedir("GET", "estado").status_code == 200
    adelantar(servidor, 14 * 60)
    assert nav.pedir("GET", "estado", x_hucha_sola="1").status_code == 200       # mirar sola no la alarga
    adelantar(servidor, 2 * 60)
    assert nav.pedir("GET", "estado").json() == {"error": "SESION"}


def test_como_mucho_ocho_horas(nav, servidor):
    for _ in range(48):
        adelantar(servidor, 10 * 60)
        nav.pedir("GET", "estado")
    adelantar(servidor, 60)
    assert nav.pedir("GET", "estado").json() == {"error": "SESION"}


def test_salir(nav):
    vieja = nav.sesion
    nav.entrar()
    assert nav.pedir("POST", "salir").status_code == 200 and nav.pedir("GET", "estado").status_code == 401
    nav.sesion = vieja
    assert nav.pedir("GET", "estado").status_code == 200
    nav.pedir("POST", "salir-todas")
    assert nav.pedir("GET", "estado").status_code == 401


def test_cambiar_la_clave_echa_a_los_demas(nav, web):
    otro = Navegador(web)
    otro.llavero = nav.llavero
    otro.entrar()
    assert nav.pedir("PUT", "clave", {"antes": "no es", "nueva": "la contraseña nueva"}).json() == {"error": "CLAVE"}
    assert nav.pedir("PUT", "clave", {"antes": CLAVE, "nueva": "corta"}).json() == {"error": "CLAVE_CORTA"}
    nav.sesion = nav.pedir("PUT", "clave", {"antes": CLAVE, "nueva": "la contraseña nueva"}).json()["sesion"]
    assert nav.pedir("GET", "estado").status_code == 200 and otro.pedir("GET", "estado").status_code == 401
    assert nav.entrar().json() == {"error": "CLAVE"} and nav.entrar("la contraseña nueva").status_code == 200


def test_varias_passkeys(nav, web):
    otra = Llavero()
    o = nav.pedir("POST", "llaves/reto").json()
    assert [x["id"] for x in o["excludeCredentials"]] == [b64url(nav.llavero.id)]
    l = nav.pedir("POST", "llaves", {"credencial": otra.crear(o), "nombre": "iPhone"}).json()["seguridad"]["llaves"]
    assert [(x["nombre"], x["esta"]) for x in l] == [("Mac", True), ("iPhone", False)]
    assert nav.pedir("DELETE", f"llaves/{b64url(nav.llavero.id)}").json() == {"error": "LLAVE_EN_USO"}
    b = Navegador(web)
    assert b.entrar(llavero=otra).status_code == 200
    assert b.pedir("DELETE", f"llaves/{b64url(nav.llavero.id)}").status_code == 200
    assert nav.pedir("GET", "estado").status_code == 401           # quien entró con la quitada, fuera
    assert nav.entrar().json() == {"error": "PASSKEY"}


def test_rehacerlo_desde_umbrel_no_toca_los_datos(servidor, conectado, web):
    n = Navegador(web)
    n.crear(servidor.panel.codigo_nuevo())
    servidor.sinc.sincronizar()
    cajas, vieja = servidor.almacen.cuantas_cajas(), n.sesion
    codigo = servidor.panel.borrar()
    n.sesion = vieja
    assert n.pedir("GET", "estado").json() == {"error": "SESION"}
    assert Navegador(web).crear(codigo).status_code == 200
    assert servidor.almacen.cuantas_cajas() == cajas > 0 and conectado.pedir("GET", "/v1/estado").status_code == 200


# ── qué enseña ──
def test_no_ensena_nada_de_la_app(conectado, servidor, banco, nav):
    conectado.pedir("PUT", "/v1/swile", {"renovacion": banco.renovacion})
    servidor.sinc.sincronizar()
    e = nav.estado()
    assert e["bancos"][0]["banco"] == "Banco Prueba" and e["bancos"][0]["cuentas"] == 1 and e["swile"]["estado"] == "conectado"
    texto = json.dumps(e, ensure_ascii=False)
    for x in ("Tienda Uno", "Empresa", "Persona", "1234", "10010", "100.10", "8750", "uid-", "SECRETA", APP_ID, "PRIVATE", "publica", banco.renovacion):
        assert x not in texto, x


def test_cerrado_no_dice_ni_que_bancos_hay(conectado, servidor, nav):
    e = nav.pedir("POST", "cerrar").json()
    assert e["abierto"] is False and "bancos" not in e and "Banco Prueba" not in json.dumps(e)
    assert nav.pedir("POST", "sincronizar").json() == {"error": "CERRADO"}


def test_en_el_disco_no_queda_la_clave_ni_la_sesion(nav, servidor, tmp_path):
    codigo = nav.pedir("POST", "iphone/codigo").json()["codigo"]
    nav.estado()
    disco = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    for x in (CLAVE.encode(), nav.sesion.encode(), codigo.encode(), codigo.replace("-", "").encode()):
        assert x not in disco


def test_los_intentos_no_tapan_la_lista(nav, servidor):
    for _ in range(300):
        servidor.almacen.suceso("entrada_fallida")
    s = nav.estado()["sucesos"]
    assert {x["que"]: x["veces"] for x in s}["entrada_fallida"] == 300 and "panel_creado" in {x["que"] for x in s}


# ── el iPhone y los bancos, desde el panel ──
def test_emparejar_y_desvincular(nav, servidor, web):
    m = IPhone(web)
    assert m.emparejar(nav.pedir("POST", "iphone/codigo").json()["codigo"]).status_code == 200
    e = nav.estado()
    assert e["iphone"]["emparejado"] and e["iphone"]["visto"] and e["abierto"]
    e = nav.pedir("DELETE", "iphone").json()
    assert e["iphone"] == {"emparejado": False, "visto": None, "habia": True} and e["abierto"] is False
    assert m.pedir("GET", "/v1/estado").json() == {"error": "FIRMA"}
    # Con el código del panel, sin las llaves de antes, no se queda nadie con los datos.
    assert IPhone(web).emparejar(nav.pedir("POST", "iphone/codigo").json()["codigo"]).json() == {"error": "OTRAS_LLAVES"}
    assert IPhone(web, m.datos, m.maestra).emparejar(nav.pedir("POST", "iphone/codigo").json()["codigo"]).status_code == 200


def test_el_codigo_del_primer_iphone_tambien_caduca(servidor, web):
    codigo = servidor.acceso.codigo_nuevo()
    servidor.acceso.reloj = lambda: time.time() + 16 * 60
    assert IPhone(web).emparejar(codigo).json() == {"error": "CODIGO"}


def test_conectar_un_banco_desde_el_panel(movil, servidor, banco, nav, web):
    assert nav.pedir("PUT", "credencial", {"app_id": APP_ID, "pem": _RSA}).json()["vuelta_registrada"]
    assert [b["nombre"] for b in nav.pedir("GET", "bancos?pais=FR").json()["bancos"]] == ["Banco Prueba", "Otro Banco"]
    assert nav.pedir("POST", "bancos", {"banco": "Banco Prueba", "pais": "FR"}).json()["url"].startswith("https")
    r = web.get(f"/banco/vuelta?code=CODIGO&state={banco.estado}")
    assert "Banco conectado" in r.text and "Volver al panel" in r.text
    dar_permiso(movil, banco)
    movil.pedir("POST", "/v1/bancos", {"banco": "Banco Prueba", "pais": "FR"})
    assert "Volver al panel" not in web.get(f"/banco/vuelta?code=CODIGO&state={banco.estado}").text
    ident = nav.estado()["bancos"][0]["id"]
    assert nav.pedir("DELETE", f"bancos/{ident}").json()["bancos"] == []


# ── la página ──
def test_pagina(nav, web):
    r = web.get("/")
    assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"] and "unsafe" not in r.headers["content-security-policy"]
    assert "style=" not in r.text and "set-cookie" not in r.headers and "strict-transport-security" not in r.headers
    for f in ("panel.js", "panel.css", "icono.svg", "texto-500.woff2"):
        assert web.get(f"/panel/{f}").status_code == 200, f
    for f in ("app.js", "OFL.txt", "..%2fapp.py", "%2e%2e/app.py", "panel.html.bak"):
        assert web.get(f"/panel/{f}").status_code == 404, f
    for f in ("/index.html", "/app.js", "/logic.js", "/app/"):       # la app no se sirve desde el Umbrel
        assert web.get(f).status_code == 404, f


def test_por_la_direccion_de_casa_solo_dice_cual_es_la_buena(nav, web):
    r = web.get("/", headers={"host": "umbrel.local:8790"})
    assert f'href="https://{HOST}/"' in r.text and "panel.js" not in r.text
    assert web.get("/panel/api/inicio", headers={"host": "umbrel.local:8790"}).status_code == 421


def test_en_otra_direccion_buena_no_se_entra(nav, web):
    r = web.post("/panel/api/reto", headers={"host": "umbrel.prueba.ts.net:9999"})
    assert r.json() == {"error": "OTRA_DIRECCION"}


# ── lo que encontró el repaso de seguridad (28 dic 2026) ──
def test_pedir_miles_de_retos_no_echa_al_dueno(nav):
    o = nav.pedir("POST", "reto").json()
    for _ in range(600):
        nav.pedir("POST", "reto")
    assert nav.pedir("POST", "entrar", {"clave": CLAVE, "credencial": nav.llavero.usar(o)}).status_code == 200


def test_cambiar_la_clave_no_cuenta_como_passkey(nav, servidor):
    adelantar(servidor, 4 * 60)
    nav.sesion = nav.pedir("PUT", "clave", {"antes": CLAVE, "nueva": "la contraseña nueva"}).json()["sesion"]
    adelantar(servidor, 2 * 60)
    assert nav.pedir("POST", "iphone/codigo").json() == {"error": "CONFIRMA"}


@pytest.mark.parametrize("que", ["quitar", "cambiar", "borrar"])
def test_una_entrada_a_medias_no_sobrevive(nav, servidor, monkeypatch, que):
    p, de_verdad = servidor.panel, servidor.panel._comprobar_clave

    def mientras(clave):
        caja = de_verdad(clave)
        if que == "quitar":
            servidor.almacen.poner_llave("otra", b"x", 0, "otra", 0)
            p.quitar_llave(b64url(nav.llavero.id))
        elif que == "cambiar":
            servidor.almacen.poner("panel_clave", p._cerrar_clave("la contraseña nueva"))
        else:
            p.borrar()
        return caja
    monkeypatch.setattr(p, "_comprobar_clave", mientras)
    nav.entrar()
    assert nav.pedir("GET", "estado").json() == {"error": "SESION"}


def test_probar_sin_passkey_no_llena_el_disco(nav, servidor):
    for _ in range(20):
        nav.pedir("POST", "entrar", {"clave": "x", "credencial": {}})
    assert {x["que"]: x["veces"] for x in nav.estado()["sucesos"]}["sin_passkey"] == 1


def test_sin_firma_no_se_lee_lo_que_mandan(movil, web):
    grande = b"x" * (17 * 1024 * 1024)          # si lo leyera antes de mirar la firma, diría GRANDE
    assert web.put("/v1/copia?anterior=0", content=grande, headers={"x-hucha-firma": "00"}).json() == {"error": "FIRMA"}
    cab = movil.cabeceras("PUT", "/v1/copia?anterior=0", b"bueno")
    assert web.put("/v1/copia?anterior=0", content=b"otro", headers=cab).json() == {"error": "FIRMA"}


def test_con_nombre_solo_vale_su_direccion(tmp_path):
    s = Servidor(tmp_path, solo=False, codigo_panel="0123456789abcdef0123", nombre="hucha")
    web = TestClient(s.web(), base_url="https://hucha.red.ts.net", follow_redirects=False)
    va = lambda h: web.get("/", headers={"host": h})                              # noqa: E731
    assert va("hucha.red.ts.net").status_code == va("hucha-1.red.ts.net").status_code == 200
    for otra in ("umbrel.red.ts.net:7801", "umbrel.red.ts.net", "hucha.red.ts.net:7801"):
        r = va(otra)
        assert r.status_code == 302 and r.headers["location"] == "https://hucha.red.ts.net/", otra
        assert web.post("/panel/api/empezar", headers={"host": otra}).status_code == 421
        assert web.get("/v1/estado", headers={"host": otra}).status_code == 421
    assert "location" not in va("umbrel.local:7801").headers and va("malo.example").status_code == 200
    n = Navegador(web)
    n.llavero = Llavero("hucha.red.ts.net")
    assert n.crear("0123456789abcdef0123").status_code == 200
    assert va("umbrel.local:7801").headers["location"] == "https://hucha.red.ts.net/"
    s.almacen.cerrar()
