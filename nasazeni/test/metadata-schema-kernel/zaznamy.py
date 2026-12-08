"""Ověřená data a atomický zápis s verzí v PostgreSQL přes místní peer účet."""
import glob
import json
import os
import pwd
import re
import socket
import struct
import subprocess
import threading
from uuid import UUID

from model import table

_PSQL_CANDIDATES = sorted(glob.glob("/usr/lib/postgresql/*/bin/psql"), reverse=True)
PSQL_BIN = _PSQL_CANDIDATES[0] if _PSQL_CANDIDATES else "psql"
PG_UNIX_SOCK = "/var/run/postgresql/.s.PGSQL.5432"
_VAR_RE = re.compile(r":'([A-Za-z_][A-Za-z0-9_]*)'")


class Problem(Exception):
    def __init__(self, status, message, details=None):
        self.status = status
        self.details = details or {}
        super().__init__(message)


def identifier(key):
    try:
        if not isinstance(key, str) or str(UUID(key)) != key:
            raise ValueError()
    except ValueError:
        raise Problem(400, "Neplatné ID") from None
    return key


def values(data, body):
    if not isinstance(body, dict) or body.keys() != data["fields"].keys():
        raise Problem(400, "Pole záznamu neodpovídají schématu")
    for key, field in data["fields"].items():
        value = body[key]
        if field["type"] == "integer":
            valid = type(value) is int and field["minimum"] <= value <= field["maximum"]
        elif field["type"] == "boolean":
            valid = type(value) is bool
        else:
            valid = isinstance(value, str) and "\x00" not in value and len(value) <= field["maxLength"]
            if valid:
                try:
                    value.encode()
                except UnicodeEncodeError:
                    valid = False
        if not valid:
            raise Problem(400, f"Neplatná hodnota pole {key}")
    return json.dumps(body, ensure_ascii=False)


def _substitute_psql_vars(sql: str, bindings: dict[str, str]) -> str:
    def repl(match):
        name = match.group(1)
        if name not in bindings:
            return match.group(0)
        val = str(bindings[name])
        if "\x00" in val:
            raise ValueError("Nulový bajt v hodnotě parametru")
        return "'" + val.replace("'", "''") + "'"
    return _VAR_RE.sub(repl, sql)


class _PgLocalClient:
    """Persistentní lokální PostgreSQL v3 klient přes Unix socket (peer auth, bez fork psql)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._db: str | None = None

    def _close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._db = None

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("PostgreSQL spojení bylo ukončeno")
            buf.extend(chunk)
        return bytes(buf)

    def _read_msg(self) -> tuple[bytes, bytes]:
        mtype = self._recv_exact(1)
        (length,) = struct.unpack("!I", self._recv_exact(4))
        payload = self._recv_exact(length - 4)
        return mtype, payload

    def _connect(self, database: str) -> None:
        self._close()
        user = pwd.getpwuid(os.geteuid()).pw_name
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(30.0)
        s.connect(PG_UNIX_SOCK)
        params = f"user\x00{user}\x00database\x00{database}\x00client_encoding\x00UTF8\x00\x00".encode("utf-8")
        startup = struct.pack("!II", 8 + len(params), 196608) + params
        s.sendall(startup)
        self._sock = s
        self._db = database
        while True:
            mtype, payload = self._read_msg()
            if mtype == b"R":
                (auth_code,) = struct.unpack("!I", payload[:4])
                if auth_code != 0:
                    self._close()
                    raise RuntimeError("Neočekávaná autentizace PostgreSQL")
            elif mtype == b"E":
                self._close()
                raise RuntimeError("Chyba připojení k PostgreSQL")
            elif mtype == b"Z":
                return

    def query_scalar(self, database: str, sql: str) -> str:
        with self._lock:
            for attempt in range(2):
                try:
                    if self._sock is None or self._db != database:
                        self._connect(database)
                    assert self._sock is not None
                    qbytes = sql.encode("utf-8") + b"\x00"
                    self._sock.sendall(b"Q" + struct.pack("!I", 4 + len(qbytes)) + qbytes)
                    rows: list[str] = []
                    err: str | None = None
                    while True:
                        mtype, payload = self._read_msg()
                        if mtype == b"D":
                            (ncols,) = struct.unpack("!H", payload[:2])
                            pos = 2
                            if ncols >= 1:
                                (col_len,) = struct.unpack("!i", payload[pos:pos + 4])
                                pos += 4
                                if col_len >= 0:
                                    rows.append(payload[pos:pos + col_len].decode("utf-8"))
                        elif mtype == b"E":
                            err = payload.decode("utf-8", errors="replace")
                        elif mtype == b"Z":
                            break
                    if err is not None:
                        raise RuntimeError("Databázový příkaz selhal")
                    return "\n".join(rows)
                except (OSError, ConnectionError):
                    self._close()
                    if attempt == 1:
                        raise
            raise RuntimeError("Databázový příkaz selhal")


_PG_CLIENT = _PgLocalClient()


def query(data, sql, **bindings):
    # Rychlá cesta přes persistentní Unix socket (peer auth, ~2-10 ms); při nedostupnosti fallback na psql.
    if os.path.exists(PG_UNIX_SOCK):
        rendered = _substitute_psql_vars(sql, bindings)
        out = _PG_CLIENT.query_scalar(data["database"], rendered)
        return json.loads(out) if out.strip() else None

    cmd = [PSQL_BIN, "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", data["database"]]
    for key, value in bindings.items():
        cmd.extend(["-v", key + "=" + value])
    try:
        out = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Vypršel čas databázového příkazu") from exc
    if out.returncode:
        raise RuntimeError("Databázový příkaz selhal")
    return json.loads(out.stdout) if out.stdout.strip() else None


def read(data, key):
    row = query(data, f"SELECT to_jsonb(r) FROM {table(data)} r WHERE id=:'id'::uuid;", id=identifier(key))
    if row is None:
        raise Problem(404, "Záznam nenalezen")
    return row


def write(data, body, key=None, version=None):
    target = table(data)
    columns = ", ".join(f'"{column}"' for column in data["fields"])
    bindings = {"body": values(data, body)}
    cast = f"jsonb_populate_record(NULL::{target}, :'body'::jsonb)"
    if key is None:
        sql = f"INSERT INTO {target} AS r ({columns}) SELECT {columns} FROM {cast} RETURNING to_jsonb(r);"
    else:
        bindings.update(id=identifier(key), version=str(version))
        sql = f"""UPDATE {target} AS r SET ({columns}) = (SELECT {columns} FROM {cast}),
                  version=r.version+1 WHERE r.id=:'id'::uuid AND r.version=:'version'::bigint
                  RETURNING to_jsonb(r);"""
    row = query(data, sql, **bindings)
    if row is None:
        read(data, key)
        raise Problem(412, "Záznam má jinou verzi")
    return row
