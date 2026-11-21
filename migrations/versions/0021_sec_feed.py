"""AR-001/006: atomic daily filing batches and dated, scoped universe releases."""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"


def scope():
    return [
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
    ]


def upgrade():
    for table, day in (("sec_batches", "day"), ("sec_universes", "effective")):
        extra = (
            [
                sa.Column("source", sa.String(256), nullable=False),
                sa.Column("sha256", sa.String(64), nullable=False),
                sa.Column("count", sa.Integer, nullable=False),
                sa.CheckConstraint("count between 0 and 4096"),
            ]
            if table == "sec_batches"
            else []
        )
        op.create_table(
            table,
            sa.Column("id", sa.String(64), primary_key=True),
            *scope(),
            sa.Column(day, sa.Date, nullable=False),
            sa.Column("payload", sa.LargeBinary, nullable=False),
            sa.Column("received", sa.DateTime(timezone=True), nullable=False),
            *extra,
            sa.UniqueConstraint("scope", "mode", day),
            sa.CheckConstraint("octet_length(payload) <= 16777216"),
        )
    op.create_table(
        "sec_filing_index",
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("sec_batches.id"), primary_key=True),
        sa.Column("cik", sa.String(10), primary_key=True),
        sa.Column("accession", sa.String(20), primary_key=True),
        *scope(),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.UniqueConstraint("scope", "mode", "cik", "accession"),
    )
    for table in ("sec_batches", "sec_filing_index", "sec_universes"):
        op.execute(
            f"CREATE TRIGGER immutable_{table} BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )


def downgrade():
    for table in ("sec_filing_index", "sec_batches", "sec_universes"):
        op.execute(
            f"DO $$ BEGIN IF EXISTS(SELECT 1 FROM {table}) THEN "
            "RAISE EXCEPTION 'Cannot discard SEC source history'; END IF; END $$"
        )
        op.drop_table(table)
