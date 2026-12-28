"""La base de datos: SQLite con todo lo privado ya cifrado antes de llegar aquí.

Lo único legible es lo imprescindible para funcionar: llaves públicas, números de orden, fechas de
escritura y tamaños. `cajas` son los sobres para el iPhone; `llaves` y `sucesos`, del panel de control
(las passkeys, solo su mitad pública, y qué ha pasado, sin nombres ni datos); `ajustes`, el resto.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

ESQUEMA = """
CREATE TABLE IF NOT EXISTS ajustes (clave TEXT PRIMARY KEY, valor BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS cajas (
    orden INTEGER PRIMARY KEY AUTOINCREMENT,   -- nunca se reutiliza: el iPhone pide «desde el N»
    ref TEXT NOT NULL UNIQUE,
    huella TEXT NOT NULL,
    sobre BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS copias (version INTEGER PRIMARY KEY, creada INTEGER NOT NULL, datos BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS usados (nonce TEXT PRIMARY KEY, hasta INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS llaves (id TEXT PRIMARY KEY, publica BLOB NOT NULL, cuenta INTEGER NOT NULL,
    nombre TEXT NOT NULL, creada INTEGER NOT NULL, usada INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sucesos (id INTEGER PRIMARY KEY AUTOINCREMENT, que TEXT NOT NULL,
    cuando INTEGER NOT NULL, veces INTEGER NOT NULL);
"""
COPIAS, SUCESOS = 10, 200


class Conflicto(Exception):
    """La copia que se quiere sustituir ya no es la última."""


class Almacen:
    def __init__(self, ruta: Path):
        ruta.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(ruta, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        self.ruta = ruta
        self._con.execute("PRAGMA secure_delete = ON")
        self._con.execute("PRAGMA synchronous = FULL")
        self._con.executescript(ESQUEMA)
        try:
            ruta.chmod(0o600)
        except OSError:
            pass

    def cerrar(self) -> None:
        with self._lock:
            self._con.close()

    def __enter__(self):
        """Una transacción: o se guarda todo o nada."""
        self._lock.acquire()
        try:
            self._con.execute("BEGIN IMMEDIATE")
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, tipo, *_):
        try:
            if not tipo:
                self._con.execute("COMMIT")
        finally:
            if self._con.in_transaction:      # hubo un fallo, o el COMMIT no pudo: nada a medias
                self._con.execute("ROLLBACK")
            self._lock.release()

    def _todo(self, sql: str, args=()) -> list:
        with self._lock:
            return self._con.execute(sql, args).fetchall()

    # ── ajustes ──
    def leer(self, clave: str) -> bytes | None:
        filas = self._todo("SELECT valor FROM ajustes WHERE clave = ?", (clave,))
        return filas[0][0] if filas else None

    def poner(self, clave: str, valor: bytes | None) -> None:
        if valor is None:
            self._todo("DELETE FROM ajustes WHERE clave = ?", (clave,))
        else:
            self._todo("INSERT INTO ajustes VALUES (?, ?) ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor",
                       (clave, valor))

    # ── sobres ──
    def huella(self, ref: str) -> str | None:
        filas = self._todo("SELECT huella FROM cajas WHERE ref = ?", (ref,))
        return filas[0][0] if filas else None

    def poner_caja(self, ref: str, huella: str, sobre: bytes) -> None:
        """Una versión nueva sustituye a la anterior y pasa al final, para que el iPhone la vea."""
        self._todo("DELETE FROM cajas WHERE ref = ?", (ref,))
        self._todo("INSERT INTO cajas (ref, huella, sobre) VALUES (?, ?, ?)", (ref, huella, sobre))

    def cajas(self, desde: int, limite: int) -> list[tuple[int, str, bytes]]:
        return self._todo("SELECT orden, ref, sobre FROM cajas WHERE orden > ? ORDER BY orden LIMIT ?", (desde, limite))

    def ultimo_orden(self) -> int:
        return self._todo("SELECT COALESCE(MAX(orden), 0) FROM cajas")[0][0]

    # ── copia de los datos del iPhone (la cifra él) ──
    def version_copia(self) -> int:
        return self._todo("SELECT COALESCE(MAX(version), 0) FROM copias")[0][0]

    def copia(self, version: int | None = None) -> tuple[int, bytes] | None:
        filas = self._todo("SELECT version, datos FROM copias WHERE version = ?", (version or self.version_copia(),))
        return filas[0] if filas else None

    def poner_copia(self, anterior: int, datos: bytes) -> int:
        with self:
            if self.version_copia() != anterior:
                raise Conflicto
            self._todo("INSERT INTO copias VALUES (?, ?, ?)", (anterior + 1, int(time.time()), datos))
            self._todo("DELETE FROM copias WHERE version <= ?", (anterior + 1 - COPIAS,))
        return anterior + 1

    def copias(self) -> list[dict]:
        return [{"version": v, "creada": c, "largo": n} for v, c, n in
                self._todo("SELECT version, creada, LENGTH(datos) FROM copias ORDER BY version DESC")]

    def cuantas_cajas(self) -> int:
        return self._todo("SELECT COUNT(*) FROM cajas")[0][0]

    # ── el panel: passkeys y lo que ha pasado ──
    def llaves(self) -> list[dict]:
        return [dict(zip(("id", "publica", "cuenta", "nombre", "creada", "usada"), f)) for f in
                self._todo("SELECT id, publica, cuenta, nombre, creada, usada FROM llaves ORDER BY creada, rowid")]

    def poner_llave(self, ident: str, publica: bytes, cuenta: int, nombre: str, cuando: int) -> None:
        self._todo("INSERT INTO llaves VALUES (?, ?, ?, ?, ?, ?)", (ident, publica, cuenta, nombre, cuando, cuando))

    def usar_llave(self, ident: str, cuenta: int, cuando: int) -> None:
        self._todo("UPDATE llaves SET cuenta = ?, usada = ? WHERE id = ?", (cuenta, cuando, ident))

    def quitar_llave(self, ident: str) -> None:
        self._todo("DELETE FROM llaves WHERE id = ?", (ident,))

    def vaciar_llaves(self) -> None:
        self._todo("DELETE FROM llaves")

    def suceso(self, que: str) -> None:
        """Solo el tipo y la hora. Lo mismo repetido en menos de una hora se cuenta en una línea: así nadie
        puede llenar la lista a base de intentos y tapar lo que importa."""
        ahora = int(time.time())
        with self._lock:
            u = self._todo("SELECT id FROM sucesos WHERE que = ? AND cuando > ? ORDER BY id DESC LIMIT 1", (que, ahora - 3600))
            if u:
                self._todo("UPDATE sucesos SET cuando = ?, veces = veces + 1 WHERE id = ?", (ahora, u[0][0]))
            else:
                self._todo("INSERT INTO sucesos (que, cuando, veces) VALUES (?, ?, 1)", (que, ahora))
                self._todo("DELETE FROM sucesos WHERE id <= (SELECT MAX(id) FROM sucesos) - ?", (SUCESOS,))

    def sucesos(self, cuantos: int = 40) -> list[dict]:
        return [{"que": q, "cuando": c, "veces": v} for q, c, v in
                self._todo("SELECT que, cuando, veces FROM sucesos ORDER BY cuando DESC, id DESC LIMIT ?", (cuantos,))]

    # ── peticiones ya usadas ──
    def estrenar(self, nonce: str, hasta: int, ahora: int) -> bool:
        """True la primera vez que se ve `nonce`; False si alguien repite una petición."""
        with self:
            self._todo("DELETE FROM usados WHERE hasta < ?", (ahora,))
            try:
                self._todo("INSERT INTO usados VALUES (?, ?)", (nonce, hasta))
                return True
            except sqlite3.IntegrityError:
                return False
