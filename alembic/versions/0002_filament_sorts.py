"""filament sorts, filament settings; v1 local filaments become sorts

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-19 10:00:00
"""
from alembic import op
import sqlalchemy as sa
import app.db


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def _sort_key(brand: str, material: str, subtype: str, color: str) -> str:
    """Frozen copy of app.filament_sorts.sort_key as of revision 0002 (no app imports)."""
    return "|".join(" ".join(p.split()).casefold() for p in (brand, material, subtype, color))


def upgrade() -> None:
    op.create_table('filament_sorts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('source', sa.String(), nullable=False),
    sa.Column('brand', sa.String(), nullable=False),
    sa.Column('material', sa.String(), nullable=False),
    sa.Column('subtype', sa.String(), nullable=False),
    sa.Column('color', sa.String(), nullable=False),
    sa.Column('rgba', sa.String(), nullable=True),
    sa.Column('price_per_kg', app.db.DecimalText(), nullable=True),
    sa.Column('remaining_g', sa.Integer(), nullable=False),
    sa.Column('spool_count', sa.Integer(), nullable=False),
    sa.Column('price_mismatch', sa.Boolean(), nullable=False),
    sa.Column('stale', sa.Boolean(), nullable=False),
    sa.Column('synced_at', sa.DateTime(), nullable=True),
    # Short name: the naming convention (ck_%(table_name)s_%(constraint_name)s) adds the prefix.
    sa.CheckConstraint('remaining_g >= 0', name='remaining_g_nonneg'),
    sa.PrimaryKeyConstraint('id', name='pk_filament_sorts'),
    sa.UniqueConstraint('source', 'key', name='uq_filament_sorts_source_key')
    )
    with op.batch_alter_table('app_settings', schema=None) as batch_op:
        batch_op.add_column(sa.Column('filament_low_grams', sa.Integer(), nullable=False,
                                      server_default='250'))
        batch_op.add_column(sa.Column('filament_sync_note', sa.String(), nullable=True))

    _local_filaments_to_sorts()


def _local_filaments_to_sorts() -> None:
    """Each v1 local filament becomes a sort; its articles point to the sort's key.

    Names that normalize to the same key share one sort (unique per source and key) (the oldest filament's price). Every
    article keeps its own filament's current price as fallback, so its price does not change.
    `local_filaments` stays (unused). Text values are copied as stored (Decimal text).
    """
    conn = op.get_bind()
    sorts = sa.table('filament_sorts', *(sa.column(c) for c in (
        'key', 'source', 'brand', 'material', 'subtype', 'color', 'price_per_kg', 'remaining_g',
        'spool_count', 'price_mismatch', 'stale')))
    articles = sa.table('articles', sa.column('id'), sa.column('filament_source'),
                        sa.column('filament_ref'), sa.column('filament_name'),
                        sa.column('filament_price_per_kg'))

    filaments = {}  # id -> (key, name, price text)
    created = set()
    for fid, name, price in conn.execute(
            sa.text("SELECT id, name, price_per_kg FROM local_filaments ORDER BY id")):
        name = name or ""
        key = _sort_key("", name, "", "")
        filaments[str(fid)] = (key, name, price)
        if key not in created:
            created.add(key)
            conn.execute(sorts.insert().values(
                key=key, source='local', brand='', material=" ".join(name.split()), subtype='',
                color='', price_per_kg=price, remaining_g=0, spool_count=0, price_mismatch=False,
                stale=False))

    for art_id, ref in conn.execute(sa.text(
            "SELECT id, filament_ref FROM articles WHERE filament_source = 'local'")).all():
        hit = filaments.get((ref or "").strip())
        values = {'filament_source': 'sort', 'filament_ref': None}
        if hit is not None:
            key, name, price = hit
            values.update(filament_ref=key, filament_name=name, filament_price_per_kg=price)
        conn.execute(articles.update().where(articles.c.id == art_id).values(**values))


def downgrade() -> None:
    """Lossy, not supported for real data: articles moved to filament_source="sort" are NOT
    pointed back to local_filaments (v1 code then sees no filament source and uses their stored
    fallback price); the filament_sorts table and both settings columns are dropped."""
    with op.batch_alter_table('app_settings', schema=None) as batch_op:
        batch_op.drop_column('filament_sync_note')
        batch_op.drop_column('filament_low_grams')
    op.drop_table('filament_sorts')
