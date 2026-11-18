"""Persistent best-effort deletion queue for operational Telegram messages."""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"


def upgrade():
    op.create_table('message_cleanup',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('message_id', sa.BigInteger(), nullable=False),
        sa.Column('action_id', sa.String(32)),
        sa.Column('run_after', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('chat_id', 'message_id'))
    op.create_index('ix_message_cleanup_action_id', 'message_cleanup', ['action_id'])
    op.create_index('ix_message_cleanup_run_after', 'message_cleanup', ['run_after'])


def downgrade():
    raise RuntimeError('Destructive downgrade disabled')
