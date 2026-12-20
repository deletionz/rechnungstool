"""several filament sorts per article (multi-color prints)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-20 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'article_filaments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('article_id', sa.Integer(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('grams', sa.String(), nullable=False),
        sa.Column('filament_source', sa.String(), nullable=True),
        sa.Column('filament_ref', sa.String(), nullable=True),
        sa.Column('filament_name', sa.String(), nullable=True),
        sa.Column('filament_price_per_kg', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(['article_id'], ['articles.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('article_filaments', schema=None) as batch_op:
        batch_op.create_index('ix_article_filaments_article_id', ['article_id'], unique=False)
    # each existing print article becomes one row: its single filament and its weight
    op.execute(
        "INSERT INTO article_filaments (article_id, position, grams, filament_source,"
        " filament_ref, filament_name, filament_price_per_kg)"
        " SELECT id, 0, COALESCE(grams, '0'), filament_source, filament_ref, filament_name,"
        " filament_price_per_kg FROM articles WHERE kind = 'print'"
    )


def downgrade() -> None:
    with op.batch_alter_table('article_filaments', schema=None) as batch_op:
        batch_op.drop_index('ix_article_filaments_article_id')
    op.drop_table('article_filaments')
