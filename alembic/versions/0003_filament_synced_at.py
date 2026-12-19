"""timestamp of the last successful Bambuddy spool sync

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-19 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('app_settings', schema=None) as batch_op:
        batch_op.add_column(sa.Column('filament_synced_at', sa.DateTime(), nullable=True))
    # NULL = stock unknown (local sorts); keeps the CHECK remaining_g >= 0 (NULL passes it).
    with op.batch_alter_table('filament_sorts', schema=None) as batch_op:
        batch_op.alter_column('remaining_g', existing_type=sa.Integer(), nullable=True)
    op.execute("UPDATE filament_sorts SET remaining_g = NULL WHERE source = 'local'")


def downgrade() -> None:
    op.execute("UPDATE filament_sorts SET remaining_g = 0 WHERE remaining_g IS NULL")
    with op.batch_alter_table('filament_sorts', schema=None) as batch_op:
        batch_op.alter_column('remaining_g', existing_type=sa.Integer(), nullable=False)
    with op.batch_alter_table('app_settings', schema=None) as batch_op:
        batch_op.drop_column('filament_synced_at')
