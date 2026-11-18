"""Initial PostgreSQL schema. Subsequent releases must use explicit migrations."""
from alembic import op
from team_bot.models import Base

revision = "0001"
down_revision = None


def upgrade():
    Base.metadata.create_all(op.get_bind(), tables=[table for name, table in Base.metadata.tables.items()
                                                  if name != 'message_cleanup'])
    op.execute("CREATE INDEX ix_messages_fts ON messages USING gin (to_tsvector('simple', text))")


def downgrade():
    raise RuntimeError("Destructive downgrade disabled; restore a verified backup instead.")
