"""AR-001/002/004: signed prior-close ranked Paper authorization."""

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"


def upgrade():
    op.add_column("risk_snapshots", sa.Column("momentum_marks", sa.JSON))
    op.create_table(
        "momentum_ranked_openings",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("session", sa.Date, nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
        sa.Column("approval", sa.JSON),
        sa.Column("revoked", sa.Boolean, nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("result", sa.JSON),
        sa.UniqueConstraint("scope", "account_id", "session", name="uq_mom_ranked_session"),
    )
    op.execute("""CREATE FUNCTION retain_ranked_momentum() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN IF TG_OP='DELETE' OR OLD.body::text IS DISTINCT FROM NEW.body::text OR OLD.scope<>NEW.scope OR
       OLD.id<>NEW.id OR OLD.account_id<>NEW.account_id OR OLD.session<>NEW.session OR (OLD.revoked AND NOT NEW.revoked) OR
       (OLD.approval IS NOT NULL AND OLD.approval::text IS DISTINCT FROM NEW.approval::text)
       THEN RAISE EXCEPTION 'Immutable ranked authorization'; END IF; RETURN NEW; END $$""")
    op.execute(
        "CREATE TRIGGER protect_ranked_momentum BEFORE UPDATE OR DELETE ON momentum_ranked_openings FOR EACH ROW EXECUTE FUNCTION retain_ranked_momentum()"
    )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM risk_snapshots WHERE momentum_marks IS NOT NULL) THEN RAISE EXCEPTION 'Retain risk marks'; END IF; END $$"
    )
    op.drop_column("risk_snapshots", "momentum_marks")
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM momentum_ranked_openings) THEN RAISE EXCEPTION 'Retain opening authorizations'; END IF; END $$"
    )
    op.drop_table("momentum_ranked_openings")
    op.execute("DROP FUNCTION retain_ranked_momentum()")
