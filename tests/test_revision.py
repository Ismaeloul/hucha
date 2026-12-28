"""Los fallos que encontró la revisión del 28 dic 2026, uno por uno."""
import sqlite3
import time
from datetime import date, timedelta

import httpx
import pytest

from conftest import HOST, dar_permiso
from hucha_servidor import swile_api
from hucha_servidor.movimientos import dia
from test_servidor import cuenta, movs

AHORA = lambda exige: None                                       # noqa: E731  «lo ha pedido él»


def hace(n):
    return (date.today() - timedelta(days=n)).isoformat()


def swile(servidor, movil, banco):
    assert movil.pedir("PUT", "/v1/swile", {"renovacion": banco.renovacion}).status_code == 200
    return servidor.sinc.secretos()["swile"]


def test_referencia_repetida_no_borra_el_anterior(conectado, servidor, banco):
    banco.movs = [banco.mov("X", 5, "50.00", "Tienda")]
    servidor.sinc.sincronizar()
    banco.movs = [banco.mov("X", 1, "20.00", "Tienda", "CRDT")]
    servidor.sinc.sincronizar(AHORA)
    assert sorted(m["centimos"] for m in movs(conectado)) == [-5000, 2000]


def test_cerrar_mientras_swile_renueva_no_pierde_la_sesion(movil, servidor, banco, monkeypatch):
    sw = swile(servidor, movil, banco)
    maestra, real = servidor.sinc.maestra, swile_api.refresh_grant

    def renueva(token):
        nuevos = real(token)
        servidor.sinc.maestra = None
        return nuevos
    monkeypatch.setattr(swile_api, "refresh_grant", renueva)
    servidor.sinc._acceso_swile(sw["sesion"], forzar=True)
    servidor.sinc.maestra = maestra
    assert servidor.sinc.secretos()["swile"]["renovacion"] == banco.renovacion


def test_commit_fallido_no_atasca(servidor, tmp_path):
    a = servidor.almacen
    a._con.execute("PRAGMA busy_timeout = 100")
    otro = sqlite3.connect(tmp_path / "hucha.db", isolation_level=None)
    otro.execute("BEGIN"); otro.execute("SELECT * FROM ajustes").fetchall()
    with pytest.raises(sqlite3.OperationalError):
        a.poner_copia(0, b"x")
    otro.execute("COMMIT"); otro.close()
    assert a.poner_copia(0, b"x") == 1


def dos_cuentas(banco, moneda="EUR", hash2="otra"):
    real = banco.__class__.__call__

    def contesta(r):
        x = real(banco, r)
        if r.url.path == "/sessions":
            d = x.json()
            d["accounts"].append({**d["accounts"][0], "uid": "uid-mala", "identification_hash": hash2, "currency": moneda})
            return httpx.Response(200, json=d)
        if "uid-mala" in r.url.path and banco.mala:
            return httpx.Response(403, json={"error": "ASPSP_ACCOUNT_NOT_ACCESSIBLE"})
        return x
    from hucha_servidor import banco_api
    banco_api.set_transport(httpx.MockTransport(contesta))


def test_una_cuenta_que_no_se_puede_leer_no_para_las_demas(conectado, servidor, banco):
    banco.mala = True
    dos_cuentas(banco)
    dar_permiso(conectado, banco)
    servidor.sinc.sincronizar()
    assert len(cuenta(conectado)) == 1 and len(movs(conectado)) == 4
    assert conectado.pedir("GET", "/v1/estado").json()["bancos"][0]["estado"] == "conectado"


def test_misma_cuenta_en_dos_monedas(conectado, servidor, banco):
    banco.mala = False
    dos_cuentas(banco, "USD", "hash-de-la-cuenta")
    dar_permiso(conectado, banco)
    servidor.sinc.sincronizar()
    assert sorted(c["moneda"] for c in cuenta(conectado)) == ["EUR", "USD"]


def test_pago_de_swile_pendiente_muchos_dias(movil, servidor, banco):
    banco.swile_ops = [banco.op("operacion-1", 0, -900), banco.op("operacion-2", 12, -1250)]
    banco.swile_ops[1]["transactions"][0]["status"] = "AUTHORIZED"
    swile(servidor, movil, banco)
    for _ in range(2):
        servidor.sinc.sincronizar(AHORA)
        assert len(cuenta(movil)[0]["pendientes"]) == 1
    banco.swile_ops[1]["transactions"][0]["status"] = "CAPTURED"
    servidor.sinc.sincronizar(AHORA)
    assert sorted(m["centimos"] for m in movs(movil)) == [-1250, -900] and cuenta(movil)[0]["pendientes"] == []


def test_estado_desconocido_de_swile_se_vuelve_a_mirar(movil, servidor, banco):
    banco.swile_ops = [banco.op("operacion-1", 0, -900), banco.op("operacion-2", 12, -1250)]
    banco.swile_ops[1]["transactions"][0]["status"] = "NUEVO"
    swile(servidor, movil, banco)
    servidor.sinc.sincronizar()
    assert servidor.sinc.secretos()["swile"]["hasta"] == hace(12)


def test_reconectar_swile_a_mitad_de_una_lectura(movil, servidor, banco, monkeypatch):
    swile(servidor, movil, banco)
    real, veces = swile_api.get_wallets, []

    def cartera(token):
        if not veces:
            veces.append(1)
            movil.pedir("PUT", "/v1/swile", {"renovacion": banco.renovacion})
            raise swile_api.SwileError("INVALID_GRANT", 400)
        return real(token)
    monkeypatch.setattr(swile_api, "get_wallets", cartera)
    servidor.sinc.sincronizar()
    sw = servidor.sinc.secretos()["swile"]
    assert (sw["estado"], sw["hasta"], movs(movil)) == ("conectado", None, [])
    servidor.sinc.sincronizar()
    assert len(movs(movil)) == 2


def test_fechas_raras_del_banco(conectado, servidor, banco):
    assert [dia(x) for x in ("2099-99-99", "2026-02-30", "2026-02-28T10:00", None)] == [None, None, "2026-02-28", None]
    banco.movs = [banco.mov("f", -20, "5.00", "Diferido"), banco.mov("r", 3, "1.00", "Bar")]
    servidor.sinc.sincronizar()
    [c] = servidor.sinc.secretos()["bancos"].popitem()[1]["cuentas"].values()
    assert c["hasta"] == hace(0) and len(movs(conectado)) == 2


def test_medio_emoji(conectado, servidor, banco):
    import json
    from hucha_servidor import banco_api
    banco.movs[0]["creditor"]["name"] = "Bar \ud83c"
    def contesta(r):
        if r.url.path.endswith("/transactions"):
            return httpx.Response(200, content=json.dumps({"transactions": banco.movs}).encode())
        return banco(r)
    banco_api.set_transport(httpx.MockTransport(contesta))
    servidor.sinc.sincronizar()
    assert len(movs(conectado)) == 4


def test_el_orden_que_devuelve_es_el_ultimo_entregado(conectado, servidor):
    servidor.sinc.sincronizar()
    r = conectado.pedir("GET", "/v1/cajas?desde=0&limite=2").json()
    assert r["orden"] == r["cajas"][-1]["orden"] < servidor.almacen.ultimo_orden()
    assert conectado.pedir("GET", "/v1/cajas?desde=77").json() == {"cajas": [], "orden": 77}


def test_detras_de_un_proxy_que_cambia_host(movil):
    c = {**movil.cabeceras("GET", "/v1/estado"), "host": "web:8000", "x-forwarded-host": HOST}
    assert movil.web.get("/v1/estado", headers=c).status_code == 200
