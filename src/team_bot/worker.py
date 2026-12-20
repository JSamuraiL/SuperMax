import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
from datetime import timedelta

from sqlalchemy import select, or_

from .config import Settings
from .db import Database, make_engine
from .models import MediaTask, utcnow
from .runtime import loop


async def tick(db, settings):
    async with db.transaction() as session:
        row = await session.scalar(select(MediaTask).where(MediaTask.state.in_(["pending", "running"]),
            or_(MediaTask.lease_until.is_(None), MediaTask.lease_until < utcnow()))
            .order_by(MediaTask.created_at).with_for_update(skip_locked=True).limit(1))
        if not row:
            return
        row.state, row.lease_until = "running", utcnow() + timedelta(minutes=10)
        identifier, kind = row.id, row.kind
    path = settings.media_dir / identifier
    result, success = {}, False
    try:
        if not path.is_file() or path.is_symlink():
            raise ValueError("invalid_path")
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
            args = [sys.executable, "-m", "team_bot.media_parser", str(path), kind]
            if settings.media_lite:
                args.append('--lite')
            if settings.asr:
                args.append("--asr")
            # No environment DB credentials; no secret files are mounted in this container.
            process = await asyncio.create_subprocess_exec(*args, stdout=output, stderr=error,
                start_new_session=True, cwd=str(Path(__file__).resolve().parent.parent),
                env={"PATH": os.environ["PATH"], "HOME": "/tmp",
                                             "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
            try:
                await asyncio.wait_for(process.wait(), timeout=90 if settings.media_lite else 480)
            finally:
                # Kill the process group, including lingering FFmpeg/Tesseract children.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.returncode != 0 or output.tell() > 2_000_000:
                raise ValueError("parser_failed")
            output.seek(0)
            result = json.loads(output.read())
            success = not result.get("error")
    except Exception as exc:
        logging.warning('media_parse_failed job=%s type=%s', identifier, type(exc).__name__)
        result = {"error": "unsafe_or_unsupported_file"}
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.warning('media_cleanup_failed job=%s', identifier)
    async with db.transaction() as session:
        row = await session.get(MediaTask, identifier, with_for_update=True)
        if row:
            row.state, row.result, row.lease_until = "done" if success else "failed", result, None


async def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    engine = make_engine("media_worker")
    try:
        await loop("media", lambda: tick(Database(engine), Settings.load()), 2)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print("WORKER_FAILED", type(exc).__name__)
        raise SystemExit(1) from None
