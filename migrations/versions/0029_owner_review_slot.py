"""Allow a funded SEC opening job to finish without creating an order intent."""

from alembic import op
import sqlalchemy as sa

revision = "0029"
down_revision = "0028"


def checks(review):
    for c in sa.inspect(op.get_bind()).get_check_constraints("opening_jobs"):
        if "state" in c["sqltext"]:
            op.drop_constraint(c["name"], "opening_jobs", type_="check")
    states = "'QUEUED','BLOCKED','TICKET_AUTHORIZED'" + (",'TICKET_REVIEWABLE'" if review else "")
    terminal = "'TICKET_AUTHORIZED'" + (",'TICKET_REVIEWABLE'" if review else "")
    op.create_check_constraint("ck_opening_state", "opening_jobs", f"state IN ({states})")
    op.create_check_constraint(
        "ck_opening_ticket", "opening_jobs", f"(state IN ({terminal}))=(ticket_id IS NOT NULL)"
    )


def upgrade():
    checks(True)


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM opening_jobs WHERE state='TICKET_REVIEWABLE')
        THEN RAISE EXCEPTION 'Cannot discard review handoff'; END IF; END $$""")
    checks(False)
