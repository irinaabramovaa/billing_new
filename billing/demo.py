"""Одноразовый локальный кластер PostgreSQL. Не использует настройки рабочей БД."""
from contextlib import contextmanager, closing
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile

import psycopg2

ROOT = Path(__file__).resolve().parents[1]


def pg_bin():
    if os.getenv("PG_BIN"):
        return Path(os.environ["PG_BIN"])
    if shutil.which("initdb"):
        return Path(shutil.which("initdb")).parent
    for folder in sorted(Path("C:/Program Files/PostgreSQL").glob("*/bin"), reverse=True):
        if (folder / "initdb.exe").exists():
            return folder
    raise RuntimeError("Укажите PG_BIN — каталог bin установленного PostgreSQL.")


@contextmanager
def sandbox(seed=True):
    bindir = pg_bin()
    with tempfile.TemporaryDirectory(prefix=".pg-") as tmp:
        base = Path(tmp)
        password = secrets.token_urlsafe(30)
        auth = base / "auth"
        auth.write_text(password + "\n", encoding="ascii")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        data = base / "data"

        def run(program, *args):
            subprocess.run([str(bindir / program), "-D", str(data), *args],
                           cwd=base, check=True, stdout=subprocess.DEVNULL, timeout=90)

        run("initdb", "-U", "demo", "--no-locale", "-E", "UTF8", "--auth=scram-sha-256",
            "--pwfile", str(auth), "--no-sync")
        auth.unlink()
        dsn = f"host=127.0.0.1 port={port} user=demo password={password} dbname=postgres connect_timeout=5"
        try:
            # Unix sockets are unnecessary: all sandbox connections use loopback TCP.
            # Avoid the system socket directory (not writable on hosted CI runners).
            options = f"-h 127.0.0.1 -p {port}"
            if os.name != "nt":
                options += " -c unix_socket_directories="
            run("pg_ctl", "-l", str(base / "postgres.log"), "-o", options, "-w", "start")
            with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
                for file in (["demo.sql", "fixtures.sql"] if seed else ["demo.sql"]):
                    cur.execute((ROOT / "sql" / file).read_text(encoding="utf-8"))
            yield dsn
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-w", "stop", "-m", "fast")
