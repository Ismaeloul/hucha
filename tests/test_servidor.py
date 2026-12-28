import base64, logging, time
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from conftest import APP_ID, HOST, IPhone, b64, dar_permiso, publica
from hucha_servidor import sincronizar, sobre
from hucha_servidor.app import Servidor


# ── quién entra ──
RUTAS = [("GET", "/v1/estado"), ("GET", "/v1/cajas"), ("GET", "/v1/copia"), ("PUT", "/v1/copia"), ("POST", "/v1/abrir"),
         ("POST", "/v1/cerrar"), ("POST", "/v1/sincronizar"), ("PUT", "/v1/bancos/credencial"), ("GET", "/v1/bancos"),
         ("POST", "/v1/bancos"), ("DELETE", "/v1/bancos/x"), ("PUT", "/v1/swile"), ("DELETE", "/v1/swile")]


def test_todas_las_rutas_estan_vigiladas(servidor):
    abiertas = {"/salud", "/v1/recuperar", "/v1/emparejar", "/banco/vuelta"}       # las del panel, en test_panel.py
    hay = {(m, r.path.replace("{id}", "x")) for r in servidor.web().routes
           if r.path not in abiertas and r.path != "/" and not r.path.startswith("/panel/")
           for m in r.methods - {"HEAD"}}
    assert hay == set(RUTAS)


@pytest.mark.parametrize("metodo,ruta", RUTAS)
def test_sin_firma_o_con_otra_llave_no_se_entra(movil, metodo, ruta):
    assert movil.web.request(metodo, ruta).json() == {"error": "FIRMA"}
    r = movil.pedir(metodo, ruta, llave=ec.generate_private_key(ec.SECP256R1()))
    assert (r.status_code, r.json()) == (401, {"error": "FIRMA"})


def test_antes_de_emparejar_no_entra_nadie(web):
    assert IPhone(web).pedir("GET", "/v1/estado").status_code == 401


def test_una_peticion_no_se_puede_repetir_ni_cambiar(movil):
    c = movil.cabeceras("GET", "/v1/estado")
    assert movil.web.get("/v1/estado", headers=c).status_code == 200
    assert movil.web.get("/v1/estado", headers=c).json() == {"error": "REPETIDA"}
    c = movil.cabeceras("GET", "/v1/cajas?desde=5")
    assert movil.web.get("/v1/cajas?desde=0", headers=c).json() == {"error": "FIRMA"}
    c = movil.cabeceras("PUT", "/v1/copia?anterior=0", b"bueno")
    assert movil.web.put("/v1/copia?anterior=0", content=b"malo", headers=c).json() == {"error": "FIRMA"}
    for desfase in (-300, 300):
        assert movil.pedir("GET", "/v1/estado", fecha=time.time() + desfase).json() == {"error": "HORA"}


def test_no_se_repite_tampoco_tras_reiniciar(servidor, movil, tmp_path):
    from starlette.testclient import TestClient
    c = movil.cabeceras("GET", "/v1/estado")
    assert movil.web.get("/v1/estado", headers=c).status_code == 200
    otro = Servidor(tmp_path, solo=False)
    try:
        assert TestClient(otro.web(), base_url=f"https://{HOST}").get("/v1/estado", headers=c).json() == {"error": "REPETIDA"}
    finally:
        otro.almacen.cerrar()


@pytest.mark.parametrize("host", ["umbrel.local", "192.168.1.5", "malo.example", "ts.net.malo.example", "xts.net", ""])
def test_solo_contesta_en_su_direccion(movil, host):
    r = movil.web.get("/v1/estado", headers={**movil.cabeceras("GET", "/v1/estado"), "host": host})
    assert r.status_code in (400, 421)


def test_cuerpo_enorme(movil):
    assert movil.web.post("/v1/emparejar", content=b"x" * 70_000).status_code == 413


@pytest.mark.parametrize("cuerpo", [b"", b"[]", b"{", b'{"maestra": 5}', b'{"maestra": "###"}', b'{"maestra": "YQ=="}',
                                    b"[" * 60_000])
def test_datos_raros_no_rompen(movil, cuerpo):
    assert movil.pedir("POST", "/v1/abrir", cuerpo=cuerpo).status_code in (409, 422)


# ── emparejar ──
def test_codigo_malo_o_usado(servidor, web):
    codigo = servidor.acceso.codigo_nuevo()
    assert IPhone(web).emparejar("AAAAA-AAAAA-AAAAA-AAAAA").json() == {"error": "CODIGO"}
    assert IPhone(web).emparejar(codigo.lower()).status_code == 200
    assert IPhone(web).emparejar(codigo).json() == {"error": "CODIGO"}


def test_emparejar_exige_tener_la_llave(servidor, web):
    m = IPhone(web)
    r = m.emparejar(servidor.acceso.codigo_nuevo(), firma=b64(publica(ec.generate_private_key(ec.SECP256R1()))))
    assert r.json() == {"error": "FIRMA"}
    assert not servidor.acceso.emparejado


def test_el_codigo_solo_no_basta_para_quedarse_con_los_datos(servidor, movil, web):
    ladron = IPhone(web)
    assert ladron.emparejar(servidor.acceso.codigo_nuevo()).json() == {"error": "OTRAS_LLAVES"}
    assert movil.pedir("GET", "/v1/estado").status_code == 200


def test_iphone_nuevo_con_codigo_de_recuperacion_echa_al_viejo(servidor, movil, web):
    codigo = servidor.acceso.codigo_nuevo()
    r = web.post("/v1/recuperar", json={"codigo": codigo}).json()
    assert base64.b64decode(r["recuperacion"]) == b"caja de recuperacion"
    nuevo = IPhone(web, movil.datos, movil.maestra)
    assert nuevo.emparejar(codigo).status_code == 200
    assert nuevo.pedir("GET", "/v1/estado").status_code == 200
    assert movil.pedir("GET", "/v1/estado").json() == {"error": "FIRMA"}


def test_recuperar_pide_codigo_y_caduca(servidor, movil, web):
    assert web.post("/v1/recuperar", json={"codigo": "nada"}).status_code == 403
    codigo = servidor.acceso.codigo_nuevo()
    servidor.acceso.reloj = lambda: time.time() + 16 * 60
    assert web.post("/v1/recuperar", json={"codigo": codigo}).status_code == 403


# ── cifrado ──
def test_solo_abre_el_sobre_su_llave_y_en_su_sitio():
    k = ec.generate_private_key(ec.SECP256R1())
    s = sobre.cerrar(publica(k), "a", {"n": "ñ"})
    assert sobre.abrir(k, "a", s) == {"n": "ñ"}
    cambiado = s[:-1] + bytes([s[-1] ^ 1])
    for llave, ref, caja in ((ec.generate_private_key(ec.SECP256R1()), "a", s), (k, "b", s), (k, "a", cambiado)):
        with pytest.raises(Exception):
            sobre.abrir(llave, ref, caja)


def test_el_tamano_no_delata():
    k = publica(ec.generate_private_key(ec.SECP256R1()))
    assert len(sobre.cerrar(k, "a", "x")) == len(sobre.cerrar(k, "a", "x" * 400))


def test_nada_legible_en_el_disco_ni_en_el_registro(conectado, servidor, banco, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    conectado.pedir("PUT", "/v1/swile", {"renovacion": banco.renovacion})
    servidor.sinc.sincronizar()
    assert len(conectado.leer()) > 5
    disco = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    prohibido = [b"Tienda Uno", b"Empresa", b"SECRETO", b"sesion-SECRETA", b"PRIVATE KEY", b"Banco Prueba", b'"fin"',
                 b"Restaurante", b"Swile", banco.renovacion.encode(), conectado.maestra, b"A" * 40, APP_ID.encode(),
                 b"Persona", b"uid-1", b"1500.00"]
    assert [p for p in prohibido if p in disco] == []
    texto = caplog.text.encode()
    assert [p for p in prohibido if p in texto] == []


# ── abrir y cerrar ──
def test_reiniciado_queda_cerrado_hasta_que_abre_el_iphone(conectado, servidor, banco):
    servidor.sinc.maestra = None                     # como tras un reinicio
    e = conectado.pedir("GET", "/v1/estado").json()
    assert e["abierto"] is False and "bancos" not in e
    assert conectado.pedir("POST", "/v1/sincronizar").status_code == 423
    with pytest.raises(sincronizar.Cerrado):
        servidor.sinc.sincronizar()
    assert conectado.pedir("POST", "/v1/abrir", {"maestra": b64(b"x" * 32)}).json() == {"error": "OTRAS_LLAVES"}
    assert conectado.abrir().json()["bancos"][0]["banco"] == "Banco Prueba"
    assert servidor.sinc.sincronizar()


# ── bancos ──
def movs(m, desde=0):
    return [c for c in m.leer(desde) if c["tipo"] == "movimiento"]


def cuenta(m):
    return [c for c in m.leer() if c["tipo"] == "cuenta"]


def test_lee_todo_y_no_repite(conectado, servidor, banco):
    servidor.sinc.sincronizar()
    todos = movs(conectado)
    assert sorted(x["centimos"] for x in todos) == [-1234, -500, -500, 150000]
    assert len({x["id"] for x in todos}) == 4
    [c] = cuenta(conectado)
    assert c["saldos"][0]["centimos"] == 10010 and [p["nombre"] for p in c["pendientes"]] == ["Cine"] and c["fin"] == "1234"
    assert banco.pedidas[-1][2]["strategy"] == "longest"
    orden = servidor.almacen.ultimo_orden()
    servidor.sinc.sincronizar(lambda exige: None)
    assert banco.pedidas[-1][2]["strategy"] == "default"
    assert movs(conectado, orden) == [] and len(movs(conectado)) == 4 and len(cuenta(conectado)) == 1


def test_pendiente_que_se_asienta_y_cambio_del_banco(conectado, servidor, banco):
    servidor.sinc.sincronizar()
    orden = servidor.almacen.ultimo_orden()
    banco.movs[-1] = banco.mov("p1", 0, "9.99", "Cine")
    banco.movs[0]["creditor"]["name"] = "Tienda Uno SA"
    servidor.sinc.sincronizar(lambda exige: None)
    assert sorted(x["nombre"] for x in movs(conectado, orden)) == ["Cine", "Tienda Uno SA"]
    assert len(movs(conectado)) == 5 and cuenta(conectado)[0]["pendientes"] == []


def test_renovar_permiso_no_duplica(conectado, servidor, banco):
    servidor.sinc.sincronizar()
    dar_permiso(conectado, banco)
    servidor.sinc.sincronizar()
    assert banco.pedidas[-1][1] == "/accounts/uid-2/transactions" and banco.pedidas[-1][2]["strategy"] == "default"
    assert len(movs(conectado)) == 4 and len(conectado.pedir("GET", "/v1/estado").json()["bancos"]) == 1


def test_cada_seis_horas_sola_y_al_momento_si_la_pide_el(conectado, servidor, banco, monkeypatch):
    servidor.sinc.sincronizar()
    n = len(banco.pedidas)
    servidor.sinc.sincronizar()
    assert len(banco.pedidas) == n
    real = sincronizar.ahora
    monkeypatch.setattr(sincronizar, "ahora", lambda: real() + timedelta(hours=6, minutes=1))
    servidor.sinc.sincronizar()
    assert len(banco.pedidas) > n and banco.cabeceras[-1] == {}


def test_al_pedirla_el_van_las_cabeceras_del_banco(conectado, servidor, banco):
    assert conectado.pedir("POST", "/v1/sincronizar").json() == {"en_marcha": True}
    for _ in range(100):
        if servidor.sinc.secretos()["bancos"] and conectado.pedir("GET", "/v1/estado").json()["bancos"][0]["ultima"]:
            break
        time.sleep(0.02)
    assert "psu-ip-address" in banco.cabeceras[-1]


@pytest.mark.parametrize("fallo,estado", [((401, "EXPIRED_SESSION"), "caducado"), ((429, "ASPSP_RATE_LIMIT_EXCEEDED"), "conectado"),
                                          ((500, "ASPSP_ERROR"), "conectado"), ((400, "RARO"), "error")])
def test_fallos_del_banco(conectado, servidor, banco, fallo, estado):
    banco.fallo = fallo
    servidor.sinc.sincronizar()
    b = conectado.pedir("GET", "/v1/estado").json()["bancos"][0]
    assert (b["estado"], b["error"]) == (estado, fallo[1]) and conectado.leer() == []
    n = len(banco.pedidas)
    servidor.sinc.sincronizar()
    assert len(banco.pedidas) == n                   # no insiste
    banco.fallo = None
    if estado != "caducado":
        servidor.sinc.sincronizar(lambda exige: None)
        assert len(movs(conectado)) == 4


def test_si_falla_a_mitad_no_queda_nada_a_medias(conectado, servidor, banco, monkeypatch):
    real, n = sincronizar.cerrar, []

    def rompe(*a):
        n.append(1)
        if len(n) == 3:
            raise RuntimeError("Tienda Uno")
        return real(*a)
    monkeypatch.setattr(sincronizar, "cerrar", rompe)
    servidor.sinc.sincronizar()
    assert conectado.leer() == [] and conectado.pedir("GET", "/v1/estado").json()["bancos"][0]["error"] == "INTERNO"
    servidor.sinc.sincronizar(lambda exige: None)
    assert len(movs(conectado)) == 4


def test_vuelta_del_banco_falsa_o_repetida(conectado, banco):
    for ruta in ("/banco/vuelta", "/banco/vuelta?code=x&state=inventado", f"/banco/vuelta?code=x&state={banco.estado}"):
        r = conectado.web.get(ruta)
        assert r.status_code == 400 and "inventado" not in r.text


def test_quitar_banco(conectado, servidor, banco):
    servidor.sinc.sincronizar()
    ident = conectado.pedir("GET", "/v1/estado").json()["bancos"][0]["id"]
    assert conectado.pedir("DELETE", f"/v1/bancos/{ident}").json()["bancos"] == []
    assert banco.pedidas[-1][:2] == ("DELETE", "/sessions/sesion-SECRETA-1")
    assert len(movs(conectado)) == 4                 # lo ya leído se queda
    assert conectado.pedir("DELETE", f"/v1/bancos/{ident}").status_code == 404


# ── Swile ──
def test_swile(movil, servidor, banco):
    assert movil.pedir("PUT", "/v1/swile", {"renovacion": "Z" * 43}).json()["error"] == "INVALID_GRANT"
    assert movil.pedir("PUT", "/v1/swile", {"renovacion": banco.renovacion}).json()["swile"]["estado"] == "conectado"
    servidor.sinc.sincronizar()
    assert sorted((x["centimos"], x["clase"]) for x in movs(movil)) == [(-1250, "gasto"), (21000, "ingreso")]
    assert cuenta(movil)[0]["saldos"][0]["centimos"] == 8750
    sesion = servidor.sinc.secretos()["swile"]["sesion"]
    servidor.sinc._acceso_swile(sesion, forzar=True)         # el token cambia cada vez y se guarda
    servidor.sinc._acceso_swile(sesion, forzar=True)
    servidor.sinc.sincronizar(lambda exige: None)
    assert len(movs(movil)) == 2
    banco.renovacion = "otra"
    with pytest.raises(Exception):
        servidor.sinc._acceso_swile(sesion, forzar=True)
    assert movil.pedir("DELETE", "/v1/swile").json()["swile"] is None


# ── copia del iPhone ──
def test_copia(movil):
    assert movil.pedir("GET", "/v1/copia").status_code == 404
    assert movil.pedir("PUT", "/v1/copia?anterior=0", cuerpo=b"uno").json() == {"version": 1}
    assert movil.pedir("PUT", "/v1/copia?anterior=0", cuerpo=b"dos").json() == {"error": "COPIA_VIEJA"}
    for i in range(1, 13):
        assert movil.pedir("PUT", f"/v1/copia?anterior={i}", cuerpo=b"c%d" % i).json() == {"version": i + 1}
    r = movil.pedir("GET", "/v1/copia")
    assert (r.content, r.headers["x-hucha-version"]) == (b"c12", "13")
    assert movil.pedir("GET", "/v1/copia?version=4").content == b"c3"
    assert movil.pedir("GET", "/v1/copia?version=3").status_code == 404
