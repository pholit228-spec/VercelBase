"""Hourly Neon/PostgreSQL snapshot sender for the Vercel bot.

The backup is read-only: it never INSERTs/UPDATEs/DELETEs anything in Neon.
If pg_dump is available in the runtime, a standard PostgreSQL custom dump is
created. Otherwise a complete logical JSON snapshot is created and gzipped.
"""

import gzip
import io
import json
import os
import shutil
import subprocess
import tempfile
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from uuid import UUID
from urllib import request

from pg_backend import connect


def _json_default(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, bytes):
        return {"__type__": "bytes", "hex": value.hex()}
    return str(value)


def _telegram_send_document(token: str, admin_id: str, path: str, caption: str):
    boundary = "----BotikBackupBoundary7f3a"
    body = io.BytesIO()

    def field(name, value):
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.write(str(value).encode())
        body.write(b"\r\n")

    field("chat_id", admin_id)
    field("caption", caption)

    filename = os.path.basename(path)
    body.write(f"--{boundary}\r\n".encode())
    body.write(
        f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode()
    )
    body.write(b"Content-Type: application/octet-stream\r\n\r\n")
    with open(path, "rb") as fh:
        shutil.copyfileobj(fh, body)
    body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())

    url = f"https://api.telegram.org/bot{token}/sendDocument"
    req = request.Request(
        url,
        data=body.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with request.urlopen(req, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))

    if not payload.get("ok"):
        raise RuntimeError(f"Telegram sendDocument failed: {payload}")

    return payload["result"]


def _remember_backup(message_result, path: str, size_bytes: int):
    document = message_result.get("document") or {}
    file_id = document.get("file_id")
    if not file_id:
        raise RuntimeError("Telegram response did not contain document.file_id")

    import psycopg

    database_url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRES_PRISMA_URL")
    )
    if not database_url:
        raise RuntimeError("DATABASE_URL is missing")

    conn = psycopg.connect(database_url, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_db_backups (
                    id BIGSERIAL PRIMARY KEY,
                    file_id TEXT NOT NULL,
                    file_unique_id TEXT,
                    filename TEXT NOT NULL,
                    size_bytes BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                INSERT INTO bot_db_backups
                    (file_id, file_unique_id, filename, size_bytes)
                VALUES (%s, %s, %s, %s)
            """, (
                file_id,
                document.get("file_unique_id"),
                os.path.basename(path),
                size_bytes,
            ))
        conn.commit()
    finally:
        conn.close()

def _logical_snapshot(output_path: str):
    import psycopg

    database_url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRES_PRISMA_URL")
    )
    if not database_url:
        raise RuntimeError("DATABASE_URL is missing")

    conn = psycopg.connect(database_url, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_type='BASE TABLE'
                  AND table_schema NOT IN ('pg_catalog', 'information_schema')
                ORDER BY table_schema, table_name
                """
            )
            tables = cur.fetchall()

            snapshot = {
                "format": "botik-neon-logical-backup-v1",
                "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "tables": [],
            }

            for schema, table in tables:
                cur.execute(
                    """
                    SELECT column_name, data_type, udt_schema, udt_name,
                           is_nullable, column_default
                    FROM information_schema.columns
                    WHERE table_schema=%s AND table_name=%s
                    ORDER BY ordinal_position
                    """,
                    (schema, table),
                )
                columns = [
                    {
                        "name": row[0],
                        "data_type": row[1],
                        "udt_schema": row[2],
                        "udt_name": row[3],
                        "nullable": row[4],
                        "default": row[5],
                    }
                    for row in cur.fetchall()
                ]

                cur.execute(
                    f'SELECT * FROM "{schema.replace(chr(34), chr(34)*2)}"."{table.replace(chr(34), chr(34)*2)}"'
                )
                rows = cur.fetchall()
                snapshot["tables"].append(
                    {
                        "schema": schema,
                        "table": table,
                        "columns": columns,
                        "row_count": len(rows),
                        "rows": [list(row) for row in rows],
                    }
                )

        with gzip.open(output_path, "wt", encoding="utf-8") as out:
            json.dump(snapshot, out, ensure_ascii=False, default=_json_default, separators=(",", ":"))
    finally:
        conn.close()


def create_backup():
    workdir = tempfile.mkdtemp(prefix="botik-backup-")
    timestamp = datetime.utcnow().strftime("%Y-%m-%d_%H-%M-%S")
    standard_dump = os.path.join(workdir, f"botik-{timestamp}.dump")
    logical_dump = os.path.join(workdir, f"botik-{timestamp}.json.gz")

    database_url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRES_PRISMA_URL")
    )
    if not database_url:
        raise RuntimeError("DATABASE_URL is missing")

    pg_dump = shutil.which("pg_dump")
    if pg_dump:
        subprocess.run(
            [
                pg_dump,
                database_url,
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                "--file",
                standard_dump,
            ],
            check=True,
            timeout=45,
        )
        return standard_dump

    _logical_snapshot(logical_dump)
    return logical_dump


def run_hourly_backup():
    token = os.environ.get("BOT_TOKEN", "").strip()
    admin_id = os.environ.get("ADMIN_ID", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is missing")
    if not admin_id:
        raise RuntimeError("ADMIN_ID is missing")

    path = create_backup()
    try:
        size_bytes = os.path.getsize(path)
        size_mb = size_bytes / 1_000_000

        if size_mb > 45:
            raise RuntimeError(
                f"Backup is {size_mb:.1f} MB, too large for safe Telegram delivery"
            )

        if size_bytes < 1_000_000:
            size_text = f"{size_mb:.3f} MB"
        else:
            size_text = f"{size_mb:.2f} MB"

        caption = (
            "🗄 BOTIK — автоматический backup Neon\n"
            f"🕐 {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC\n"
            f"📦 {size_text}\n"
            "🔒 Backup только для ADMIN_ID"
        )

        result = _telegram_send_document(token, admin_id, path, caption)
        _remember_backup(result, path, size_bytes)

        return {
            "file": os.path.basename(path),
            "size_mb": round(size_mb, 3),
            "size_text": size_text,
        }
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            Path(path).parent.rmdir()
        except OSError:
            pass
