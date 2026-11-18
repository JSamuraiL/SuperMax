"""Destructive restore test runs ONLY in the explicitly isolated tmpfs test DB."""
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.getenv('TEST_DATABASE') != '1', reason='isolated PostgreSQL required')


def test_encrypted_backup_restore():
    from team_bot.manage import backup, restore, pg_command
    pg_command('psql', '-c', "INSERT INTO groups(chat_id,capture,active,settings,version,epoch) "
               "VALUES(-900099,false,true,'{}',1,1)")
    backup()
    path = sorted(Path('/backups').glob('*.backup.enc'))[-1]
    assert b'PGDMP' not in path.read_bytes()
    pg_command('psql', '-c', 'DELETE FROM groups WHERE chat_id=-900099')
    restore(str(path), '/backups/deletions.latest.enc', 'RESTORE_STOPPED_BOT')
    result = pg_command('psql', '-tAc', 'SELECT count(*) FROM groups WHERE chat_id=-900099')
    assert result.strip() == b'1'
    pg_command('psql', '-c', 'DELETE FROM groups WHERE chat_id=-900099')
