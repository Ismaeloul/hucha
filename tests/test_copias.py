"""Copias de seguridad automáticas (app/backups.py). Todo en carpetas temporales."""
import os
import sqlite3
from datetime import date, datetime, timedelta

import pytest

from app import backups, db, repo


@pytest.fixture(autouse=True)
def _sin_error_en_memoria(monkeypatch):
    monkeypatch.setattr(backups, "_last_error", None)


def _fake(folder, day: date, hour: int = 9) -> None:
    """Una copia inventada de ese día (un fichero con el nombre de las copias)."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"hucha-{day.isoformat()}.db"
    path.write_bytes(b"copia")
    stamp = datetime(day.year, day.month, day.day, hour).timestamp()
    os.utime(path, (stamp, stamp))


def test_la_carpeta_sale_de_donde_esta_la_base_de_datos(db_path, tmp_path, monkeypatch):
    assert backups.folder() == db_path.parent / "copias"
    otra = tmp_path / "otro sitio" / "mis datos.db"
    monkeypatch.setenv("HUCHA_DB", str(otra))
    assert backups.folder() == otra.parent / "copias"


def test_copia_entera_y_legible(empty_db):
    repo.add_transaction("revolut", 1234, "Panadería inventada", when=date(2026, 12, 1), kind="gasto")
    copy = backups.make(datetime(2026, 12, 20, 10, 30))
    assert copy["name"] == "hucha-2026-12-20.db" and copy["path"].parent == backups.folder()
    con = sqlite3.connect(copy["path"])
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT description, amount_cents FROM transactions").fetchall() == [
            ("Panadería inventada", -1234)]
    finally:
        con.close()
    # No quedan temporales ni ficheros auxiliares de SQLite
    assert sorted(p.name for p in backups.folder().iterdir()) == ["hucha-2026-12-20.db"]
    # La copia es de ese momento: lo que se apunta después no está en ella
    repo.add_transaction("revolut", 500, "Otra cosa", when=date(2026, 12, 2), kind="gasto")
    con = sqlite3.connect(copy["path"])
    try:
        assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    finally:
        con.close()


def test_solo_cuando_la_ultima_tiene_mas_de_20_horas(empty_db):
    t0 = datetime(2026, 12, 20, 8, 0)
    assert backups.due(t0)
    assert backups.run(now=t0)["made"]
    assert not backups.due(t0 + timedelta(hours=19, minutes=59))
    r = backups.run(now=t0 + timedelta(hours=5))
    assert r == {"made": False, "ok": True, "error": "", "copy": None}
    assert backups.due(t0 + timedelta(hours=20))
    assert backups.run(now=t0 + timedelta(hours=26))["made"]
    assert [c["name"] for c in backups.copies()] == ["hucha-2026-12-20.db", "hucha-2026-12-21.db"]


def test_el_boton_copia_siempre_y_sustituye_la_de_hoy(empty_db):
    t0 = datetime(2026, 12, 20, 8, 0)
    backups.run(now=t0)
    repo.add_transaction("revolut", 700, "Compra de la tarde", when=date(2026, 12, 20), kind="gasto")
    r = backups.run(force=True, now=t0 + timedelta(hours=1))
    assert r["made"] and len(backups.copies()) == 1
    con = sqlite3.connect(r["copy"]["path"])
    try:
        assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    finally:
        con.close()


def test_que_se_conserva():
    today = date(2026, 12, 20)
    days = [today - timedelta(days=i) for i in range(400)]
    kept = backups.keep(days, today)
    assert {today - timedelta(days=i) for i in range(14)} <= kept
    firsts = {date(2026, m, 1) for m in (7, 8, 9, 10, 11, 12)}
    assert kept == {today - timedelta(days=i) for i in range(14)} | firsts
    # «La primera del mes» es la primera que HAY, no el día 1
    assert backups.keep([date(2026, 10, 9), date(2026, 10, 30)], today) == {date(2026, 10, 9), date(2026, 10, 30)}
    huecos = [date(2026, 10, 9), date(2026, 10, 30)] + [date(2026, 12, d) for d in range(1, 21)]
    assert date(2026, 10, 9) in backups.keep(huecos, today) and date(2026, 10, 30) not in backups.keep(huecos, today)
    # Con el año de por medio
    assert date(2025, 9, 3) in backups.keep([date(2025, 9, 3)] + [date(2026, 2, d) for d in range(1, 20)], date(2026, 2, 19))
    assert date(2025, 8, 3) not in backups.keep([date(2025, 8, 3)] + [date(2026, 2, d) for d in range(1, 20)], date(2026, 2, 19))


def test_limpia_solo_lo_suyo(empty_db):
    folder = backups.folder()
    today = date(2026, 12, 20)
    for i in range(1, 60):
        _fake(folder, today - timedelta(days=i))
    ajenos = ["hucha.db", "hucha-2026-01-01.db.bak", "hucha-2026-1-1.db", "Hucha-2026-01-01.db", "notas.txt",
              "hucha-2026-01-01.sqlite", "copia de hucha-2026-01-01.db", "hucha-2026-13-45.db",
              "hucha.db.antes-de-reglas-v3"]
    for name in ajenos:
        (folder / name).write_bytes(b"no es mio")
    (folder / "hucha-2026-02-02.db").unlink(missing_ok=True)
    (folder / "hucha-2026-02-02.db").mkdir()           # una carpeta con el nombre de una copia: tampoco
    backups.make(datetime(2026, 12, 20, 9, 0))
    names = {p.name for p in folder.iterdir()}
    assert set(ajenos) <= names and "hucha-2026-02-02.db" in names
    mine = [c["day"] for c in backups.copies()]
    assert mine == sorted({today - timedelta(days=i) for i in range(14)} | {date(2026, 12, 1), date(2026, 11, 1), date(2026, 10, 22)})
    # Otra pasada no borra nada más
    assert backups.prune(today) == 0


def test_un_fallo_no_lanza_y_se_ensena(empty_db, monkeypatch):
    backups.make(datetime(2026, 12, 19, 9, 0))
    buena = backups.copies()[0]["path"].read_bytes()

    def roto(*a, **k):
        raise PermissionError("C:/ruta/secreta/inventada")
    with monkeypatch.context() as m:
        m.setattr(backups.os, "replace", roto)
        r = backups.run(force=True, now=datetime(2026, 12, 19, 15, 0))
    assert r["ok"] is False and r["made"] is False and "permiso" in r["error"] and "secreta" not in r["error"]
    err = backups.status()["error"]
    assert err and "permiso" in err["text"] and err["when"] == datetime(2026, 12, 19, 15, 0)
    # La copia buena sigue intacta y no queda el temporal
    assert backups.copies()[0]["path"].read_bytes() == buena
    assert [p.name for p in backups.folder().iterdir()] == ["hucha-2026-12-19.db"]
    # El fallo sobrevive a un reinicio (se guarda en ajustes) y se borra con la siguiente copia buena
    monkeypatch.setattr(backups, "_last_error", None)
    assert backups.last_error()["text"] == err["text"]
    assert backups.run(force=True, now=datetime(2026, 12, 20, 9, 0))["ok"]
    assert backups.status()["error"] is None and repo.get_setting(backups.ERROR_KEY, "") == ""


def test_copia_rota_no_sustituye_a_la_buena(empty_db, monkeypatch):
    backups.make(datetime(2026, 12, 20, 9, 0))
    buena = backups.copies()[0]["path"].read_bytes()

    class Destino:
        """La conexión de destino, pero su comprobación dice que la copia está mal."""
        def __init__(self, con):
            self.con = con

        def execute(self, sql):
            return sqlite3.connect(":memory:").execute("SELECT 'database disk image is malformed'")

        def close(self):
            self.con.close()

    class Origen:
        def __init__(self, con):
            self.con = con

        def backup(self, dst):
            self.con.backup(dst.con)

        def close(self):
            self.con.close()

    def connect(path, *a, **k):
        con = sqlite3.connect(path, *a, **k)
        return Destino(con) if str(path).endswith(".tmp") else Origen(con)
    falso = type("Sqlite", (), {"connect": staticmethod(connect), "Error": sqlite3.Error})
    monkeypatch.setattr(backups, "sqlite3", falso)
    r = backups.run(force=True, now=datetime(2026, 12, 20, 11, 0))
    assert r["ok"] is False and "comprobación" in r["error"]
    assert backups.copies()[0]["path"].read_bytes() == buena
    assert [p.name for p in backups.folder().iterdir()] == ["hucha-2026-12-20.db"]


def test_sin_base_de_datos_no_crea_nada(db_path):
    r = backups.run(force=True)
    assert r["ok"] is False and not db_path.exists() and not backups.folder().exists()


def test_no_corre_en_los_tests(client):
    assert backups.scheduler_allowed() is False
    assert backups.start_scheduler() is False and backups._thread is None
    client.get("/")
    assert not backups.folder().exists()


def test_el_hilo_arranca_si_se_pide_y_para(empty_db, monkeypatch):
    monkeypatch.setattr(backups, "FIRST_TICK_SECONDS", 0.01)
    monkeypatch.setattr(backups, "TICK_SECONDS", 30)
    assert backups.start_scheduler(force=True) is True
    try:
        assert backups.start_scheduler(force=True) is False        # nunca dos
        for _ in range(200):
            if backups.copies():
                break
            backups._stop.wait(0.02)
        assert len(backups.copies()) == 1
    finally:
        backups.stop_scheduler()
        backups._thread.join(2)
        assert not backups._thread.is_alive()
        monkeypatch.setattr(backups, "_thread", None)


def test_tarjeta_de_ajustes_y_boton(client):
    page = client.get("/ajustes").text
    assert "Copias de seguridad" in page and "Todavía no hay ninguna copia" in page
    assert "Hacer una copia ahora" in page and 'action="/ajustes/copias"' in page
    assert "Restaurar" not in page
    assert str(backups.folder()) in page.replace("&#92;", "\\")
    r = client.post("/ajustes/copias", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/ajustes?toast=") and "kind=" not in r.headers["location"]
    assert len(backups.copies()) == 1
    page = client.get("/ajustes").text
    assert "Última copia: hoy a las" in page and "Hay 1 copia guardada" in page
    assert "Todavía no hay ninguna copia" not in page


def test_boton_con_fallo_avisa_y_no_rompe(client, monkeypatch):
    def roto(now=None):
        raise backups.BackupError("No queda sitio en el disco.")
    monkeypatch.setattr(backups, "make", roto)
    r = client.post("/ajustes/copias", follow_redirects=False)
    assert r.status_code == 303 and "kind=error" in r.headers["location"]
    page = client.get("/ajustes").text
    assert "La última copia no se pudo hacer" in page and "No queda sitio en el disco." in page


def test_tamano_en_palabras():
    assert backups.size_text(812) == "812 B"
    assert backups.size_text(812_400) == "812 kB"
    assert backups.size_text(1_449_000) == "1,4 MB"


# ───────────────────────── lo que encontró la revisión ─────────────────────────

def test_una_copia_del_futuro_no_para_las_automaticas(empty_db):
    now = datetime(2026, 12, 20, 8, 0)
    _fake(backups.folder(), date(2027, 6, 1))                  # nombre y hora posteriores a ahora
    assert backups.due(now) and backups.due(now + timedelta(days=3))
    assert backups.run(now=now)["made"]
    assert not backups.due(now + timedelta(hours=5)) and backups.due(now + timedelta(hours=21))
    # Una copia vieja devuelta a la carpeta con la hora de hoy tampoco manda: decide la del día más reciente.
    vieja = backups.folder() / "hucha-2026-11-02.db"
    vieja.write_bytes(b"copia")
    stamp = (now + timedelta(hours=20)).timestamp()
    os.utime(vieja, (stamp, stamp))
    assert backups.due(now + timedelta(hours=21))


def test_la_tarjeta_dice_que_la_copia_lleva_las_claves(client):
    page = client.get("/ajustes").text
    assert "Cada copia lleva todo lo que hay en Hucha" in page and "clave de Anthropic" in page
    assert "no la compartas" in page
