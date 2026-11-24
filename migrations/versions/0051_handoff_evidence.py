"""AR-002 / BT1: only a correlated parent observation identifies an order."""

from alembic import op

revision = "0051_handoff_evidence"
down_revision = "0050_dated_trial"

VIEW = """CREATE OR REPLACE VIEW paper_validation_handoff_status AS
    SELECT t.id,t.scope,t.desk,t.client_id,
        CASE WHEN t.client_id IS NULL THEN 'UNCLAIMED'
             WHEN EXISTS (SELECT 1 FROM paper_validation_order_reads r
                          WHERE r.ticket=t.id {predicate})
             THEN 'BROKER_ORDER_IDENTIFIED' ELSE 'UNKNOWN_IN_FLIGHT' END AS handoff_status
    FROM paper_validation_tickets t"""

# The positive receipt written by validation_order_read.reconcile contains the
# broker UUID and exact durable client ID. Recovery commands and error/disposition
# receipts share this table; none is itself an observation of the parent.
POSITIVE = """AND r.body->>'client'=t.client_id
    AND r.body->>'parent' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    AND r.body ?& ARRAY['observedAt','state','filled','children']
    AND jsonb_typeof(r.body->'children')='array'"""


def upgrade():
    op.execute(VIEW.format(predicate=POSITIVE))


def downgrade():
    op.execute(VIEW.format(predicate=""))
