"""Freeze exact ticket claims; legacy rows lack execution bindings and stay ineligible."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

WAL = "'INTENT','DISPATCH_STARTED','FILL','PARTIAL_FILL','REJECT','UNKNOWN','BUST','CORRECTION'"
STATUS = "'INTENT','DISPATCHED','FILLED','PARTIAL_FILL','REJECTED','UNKNOWN','CANCELLED'"


def enums(new: bool) -> None:
    for table, field, constraint, values, extra in (
        ("order_wal_events", "event_type", "ck_wal_event_type", WAL, "ACK"),
        ("order_projections", "status", "ck_order_projection_status", STATUS, "ACKNOWLEDGED"),
    ):
        op.drop_constraint(constraint, table)
        values += f",'{extra}'" if new else ""
        op.create_check_constraint(constraint, table, f"{field} IN ({values})")


def upgrade() -> None:
    op.add_column("tickets", sa.Column("revision", sa.Integer, nullable=False, server_default="1"))
    for name, length in (
        ("mode", 16),
        ("policy_version", 64),
        ("entry_tif", 8),
        ("stop_tif", 8),
        ("manifest_digest", 64),
    ):
        op.add_column("tickets", sa.Column(name, sa.String(length)))
    for name in ("evidence_at", "evidence_expires_at"):
        op.add_column("tickets", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("ticket_legs", sa.Column("broker_account_ref", sa.String(256)))
    op.create_table(
        "ticket_signers",
        sa.Column("key_id", sa.String(128), primary_key=True),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("public_key_hex", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked", sa.Boolean, nullable=False),
    )
    op.create_table(
        "ticket_claims",
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id"), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("command_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("manifest", sa.Text, nullable=False),
        sa.Column("enrolled_key_id", sa.String(128)),
        sa.Column("signature_hex", sa.String(128)),
        sa.Column("result_json", sa.Text, nullable=False),
        sa.UniqueConstraint("scope", "command_key", name="uq_ticket_claim_command"),
    )
    op.execute("""
        CREATE FUNCTION reject_ticket_claim_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'ticket claims are append-only'; END; $$""")
    op.execute("""
        CREATE TRIGGER immutable_ticket_claim BEFORE UPDATE OR DELETE ON ticket_claims
        FOR EACH ROW EXECUTE FUNCTION reject_ticket_claim_change()""")
    enums(True)
    # A reviewed revision must not be republished under the same identity. Status
    # and channel are projections; only they and the approval time remain mutable.
    op.execute("""
        CREATE FUNCTION protect_frozen_ticket() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF OLD.manifest_digest IS NOT NULL AND
            (to_jsonb(OLD) - ARRAY['status','channel','authorized_at']) IS DISTINCT FROM
            (to_jsonb(NEW) - ARRAY['status','channel','authorized_at']) THEN
            RAISE EXCEPTION 'ticket terms frozen';
          END IF;
          RETURN NEW;
        END; $$""")
    op.execute("""CREATE TRIGGER frozen_ticket BEFORE UPDATE ON tickets FOR EACH ROW
                  EXECUTE FUNCTION protect_frozen_ticket()""")
    op.execute("""
        CREATE FUNCTION protect_frozen_leg() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP <> 'INSERT' AND
             (SELECT manifest_digest FROM tickets WHERE id = OLD.ticket_id FOR UPDATE)
             IS NOT NULL THEN RAISE EXCEPTION 'ticket legs frozen'; END IF;
          IF TG_OP <> 'DELETE' AND
             (SELECT manifest_digest FROM tickets WHERE id = NEW.ticket_id FOR UPDATE)
             IS NOT NULL THEN RAISE EXCEPTION 'ticket legs frozen'; END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          RETURN NEW;
        END; $$""")
    op.execute("""CREATE TRIGGER frozen_leg BEFORE INSERT OR UPDATE OR DELETE ON ticket_legs
                  FOR EACH ROW EXECUTE FUNCTION protect_frozen_leg()""")


def downgrade() -> None:
    # Never downgrade away a consumed grant. Restore a pre-0003 backup only
    # under the separate reconciliation procedure with workers disabled.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM ticket_claims) THEN
            RAISE EXCEPTION 'cannot downgrade a database with consumed ticket claims';
          END IF;
        END; $$""")
    # Old schema cannot represent ACK. Do not silently destroy/relabel observations.
    enums(False)
    op.execute("DROP TRIGGER frozen_ticket ON tickets")
    op.execute("DROP FUNCTION protect_frozen_ticket()")
    op.execute("DROP TRIGGER frozen_leg ON ticket_legs")
    op.execute("DROP FUNCTION protect_frozen_leg()")
    op.drop_table("ticket_claims")
    op.drop_table("ticket_signers")
    op.execute("DROP FUNCTION reject_ticket_claim_change()")
    op.drop_column("ticket_legs", "broker_account_ref")
    for name in (
        "evidence_expires_at",
        "evidence_at",
        "manifest_digest",
        "stop_tif",
        "entry_tif",
        "policy_version",
        "mode",
        "revision",
    ):
        op.drop_column("tickets", name)
