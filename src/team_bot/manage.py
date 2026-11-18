"""Operator commands. Never print secret values or exception bodies."""
import argparse
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import secrets
import subprocess
import tarfile

from cryptography.fernet import Fernet
from sqlalchemy import text, select, delete

from .config import secret
from .db import make_engine, Database
from .models import Group, Key, Scope, Message, Summary, ContextImport, Outbox, Job, Reminder, Binding
from .security import Vault


async def provision():
    engine = make_engine("postgres")
    async with engine.begin() as connection:
        for role, filename in (("bot_app", "db_bot_password"), ("media_worker", "db_worker_password")):
            password = secret(filename)
            # Password grammar is generated locally, rejecting SQL syntax before role DDL.
            import re
            if not re.fullmatch(r"[A-Za-z0-9_-]{24,100}", password):
                raise ValueError("Use setup-generated database passwords")
            exists = await connection.scalar(text("SELECT 1 FROM pg_roles WHERE rolname=:role"), {"role": role})
            await connection.exec_driver_sql(
                f"{'ALTER' if exists else 'CREATE'} ROLE {role} LOGIN PASSWORD '{password}'")
        await connection.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        await connection.exec_driver_sql("GRANT USAGE ON SCHEMA public TO bot_app, media_worker")
        await connection.exec_driver_sql("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO bot_app")
        await connection.exec_driver_sql("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO bot_app")
        await connection.exec_driver_sql("REVOKE ALL ON alembic_version FROM bot_app")
        await connection.exec_driver_sql("GRANT SELECT, UPDATE ON media_tasks TO media_worker")
        await connection.exec_driver_sql("REVOKE CONNECT ON DATABASE " + connection.dialect.identifier_preparer.quote(
            connection.engine.url.database) + " FROM PUBLIC")
        await connection.exec_driver_sql("GRANT CONNECT ON DATABASE " + connection.dialect.identifier_preparer.quote(
            connection.engine.url.database) + " TO bot_app, media_worker")
    await engine.dispose()


def setup(folder: Path):
    folder.mkdir(exist_ok=True)
    values = {"master_key": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
              "backup_key": Fernet.generate_key().decode(),
              "db_admin_password": secrets.token_urlsafe(32), "db_bot_password": secrets.token_urlsafe(32),
              "db_worker_password": secrets.token_urlsafe(32), "bot_token": "PASTE_BOTFATHER_TOKEN_HERE"}
    for name, value in values.items():
        path = folder / (name + ".txt")
        if not path.exists():
            with path.open("x", encoding="utf-8") as file:
                file.write(value)
            path.chmod(0o600)
    print("Secret files prepared; existing files were not overwritten. Edit bot_token.txt privately.")


def pg_command(command, *extra, input_data=None):
    import os
    env = {**os.environ, "PGPASSWORD": secret("db_admin_password")}
    result = subprocess.run([command, "-h", "db", "-U", "postgres", "-d",
                             os.getenv("POSTGRES_DB", "supermax"), *extra],
                            input=input_data, capture_output=True, env=env, check=False)
    if result.returncode:
        raise RuntimeError("PostgreSQL tool failed; details suppressed to protect secrets")
    return result.stdout


async def journal():
    from .models import Tombstone
    engine = make_engine("postgres")
    async with Database(engine).transaction() as session:
        rows = (await session.scalars(select(Tombstone))).all()
        data = [{"id": r.id, "payload": r.payload, "at": r.created_at.isoformat()} for r in rows]
    await engine.dispose()
    return data


def backup():
    root = Path("/backups")
    root.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    cipher = Fernet(secret("backup_key").encode())
    dump = pg_command("pg_dump", "-Fc", "--no-owner", "--no-acl")
    deletions = asyncio.run(journal())
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, value in (("database.dump", dump), ("deletions.json", json.dumps(deletions).encode())):
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    encrypted = cipher.encrypt(stream.getvalue())
    destination = root / (stamp + ".backup.enc")
    destination.write_bytes(encrypted)
    destination.with_suffix(".sha256").write_text(hashlib.sha256(encrypted).hexdigest(), encoding="ascii")
    # Independent up-to-date deletion journal, needed when an older DB dump is restored.
    (root / "deletions.latest.enc").write_bytes(cipher.encrypt(json.dumps(deletions).encode()))
    # Keep seven completed daily generations. Never delete unrelated files.
    generations = sorted(root.glob("*.backup.enc"), reverse=True)
    for old in generations[7:]:
        old.unlink()
        old.with_suffix(".sha256").unlink(missing_ok=True)
    print("BACKUP_OK", destination.name, "Copy encrypted backup and latest journal OFF this PC.")


def backup_daemon():
    import time
    root = Path("/backups")
    root.mkdir(exist_ok=True)
    while True:
        try:
            generations = sorted(root.glob("*.backup.enc"))
            if not generations or time.time() - generations[-1].stat().st_mtime >= 86400:
                backup()
            # Atomic independent journal refresh every minute, including after a privacy deletion.
            cipher = Fernet(secret("backup_key").encode())
            target = root / "deletions.latest.enc"
            temp = root / ".deletions.tmp"
            temp.write_bytes(cipher.encrypt(json.dumps(asyncio.run(journal())).encode()))
            temp.replace(target)
            print("BACKUP_JOURNAL_OK")
        except Exception as exc:
            print("BACKUP_FAILED", type(exc).__name__)
        time.sleep(60)


async def restore_privacy(deletions):
    engine = make_engine("postgres")
    async with Database(engine).transaction() as session:
        for item in deletions:
            payload = item["payload"]
            kind = payload["kind"]
            if kind == "message":
                await session.execute(delete(Message).where(Message.chat_id == payload["chat"],
                                                             Message.message_id == payload["message"]))
            elif kind == "import":
                await session.execute(delete(ContextImport).where(ContextImport.id == payload["id"]))
            elif kind == "reminder":
                await session.execute(delete(Reminder).where(Reminder.id == payload["id"]))
            elif kind in ("purge", "delete_me", "delete_group"):
                scopes = list((await session.scalars(select(Scope.id).where(
                    Scope.group_id == payload["group"]))).all())
                cond = Message.scope_id.in_([payload["scope"]] if kind == "purge" else scopes)
                if kind == "delete_me":
                    cond &= Message.user_id == payload["user"]
                await session.execute(delete(Message).where(cond))
                if kind == "delete_group":
                    await session.execute(delete(Key).where(Key.group_id == payload["group"]))
                    await session.execute(delete(Reminder).where(Reminder.group_id == payload["group"]))
                    await session.execute(delete(Binding).where(Binding.group_id == payload["group"]))
                    group = await session.get(Group, payload["group"])
                    if group:
                        group.capture, group.settings, group.timezone = False, {}, None
                elif kind == "delete_me":
                    await session.execute(delete(Reminder).where(Reminder.group_id == payload["group"],
                                                                 Reminder.owner == payload["user"]))
        # Conservative recovery: all derived memory and delivery queues are invalidated.
        for table in (Summary, ContextImport, Outbox, Job):
            await session.execute(delete(table))
        from .models import Pending, MediaTask, CleanupMessage
        for table in (Pending, MediaTask, CleanupMessage):
            await session.execute(delete(table))
        # No automatic replay of reminders from a potentially stale snapshot.
        await session.execute(text("UPDATE reminders SET active=false, status='restore_review', version=version+1"))
        await session.execute(text("UPDATE groups SET epoch=epoch+1"))
    await engine.dispose()


def restore(path, journal_path, confirm):
    if confirm != "RESTORE_STOPPED_BOT":
        raise ValueError("Stop bot/worker first and supply --confirm RESTORE_STOPPED_BOT")
    cipher = Fernet(secret("backup_key").encode())
    with tarfile.open(fileobj=io.BytesIO(cipher.decrypt(Path(path).read_bytes()))) as archive:
        dump = archive.extractfile("database.dump").read()
    deletions = json.loads(cipher.decrypt(Path(journal_path).read_bytes()))
    # Explicit operator-authorized restoration only. No host archive extraction.
    pg_command("pg_restore", "--exit-on-error", "--single-transaction", "--clean", "--if-exists",
               "--no-owner", "--no-acl", input_data=dump)
    asyncio.run(restore_privacy(deletions))
    asyncio.run(provision())
    print("RESTORE_OK: queues cleared, reminders PAUSED for review. Verify privacy journal freshness.")


async def bind_server(group_id, user_id, key_file):
    # Identity and current admin permissions are checked even for operator-assisted binding.
    from .network import create_bot
    from .security import is_admin
    from .openrouter import create_router
    from .config import Settings
    engine = make_engine("bot_app")
    bot = create_bot()
    router = create_router(Settings.load())
    try:
        async with Database(engine).transaction() as session:
            group = await session.get(Group, group_id)
            if not group or not await is_admin(bot, group.chat_id, user_id):
                raise ValueError("Admin verification failed")
            key = Path(key_file).read_text().strip()
            await router.validate_key(key)
            await session.merge(Key(group_id=group_id, ciphertext=Vault(secret("master_key")).encrypt(group_id, key),
                                    bound_by=user_id))
        print("KEY_CONNECTED")
    finally:
        await router.client.aclose()
        await bot.session.close()
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("setup")
    init.add_argument("--directory", default="secrets")
    sub.add_parser("migrate")
    sub.add_parser("backup")
    sub.add_parser("backup-daemon")
    recover = sub.add_parser("restore")
    recover.add_argument("path")
    recover.add_argument("--journal", required=True)
    recover.add_argument("--confirm", required=True)
    bind = sub.add_parser("bind-key")
    bind.add_argument("group_id", type=int)
    bind.add_argument("admin_user_id", type=int)
    bind.add_argument("key_file")
    args = parser.parse_args()
    if args.command == "setup":
        setup(Path(args.directory))
    elif args.command == "migrate":
        from alembic.config import Config
        from alembic import command
        command.upgrade(Config("alembic.ini"), "head")
        asyncio.run(provision())
        print("MIGRATIONS_OK")
    elif args.command == "backup":
        backup()
    elif args.command == "backup-daemon":
        backup_daemon()
    elif args.command == "restore":
        restore(args.path, args.journal, args.confirm)
    elif args.command == "bind-key":
        asyncio.run(bind_server(args.group_id, args.admin_user_id, args.key_file))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("OPERATION_FAILED", type(exc).__name__, "Values suppressed; check documentation.")
        raise SystemExit(1) from None
