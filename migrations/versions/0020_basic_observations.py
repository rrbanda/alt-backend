"""AR-001/006: independent scheduled Basic observation, no execution authority."""

from alembic import op
import sqlalchemy as sa

revision = "0020"
down_revision = "0019"


def upgrade():
    op.create_table(
        "basic_observations",
        sa.Column("job_id", sa.String(64), sa.ForeignKey("opening_jobs.id"), primary_key=True),
        sa.Column("outcome", sa.JSON(), nullable=True),
    )
    op.execute("""CREATE FUNCTION retain_basic_observation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF TG_OP='DELETE' OR OLD.outcome IS NOT NULL OR OLD.job_id<>NEW.job_id THEN
        RAISE EXCEPTION 'Basic observation retained'; END IF; RETURN NEW; END; $$""")
    op.execute("""CREATE TRIGGER freeze_basic_observation BEFORE UPDATE OR DELETE ON basic_observations
                FOR EACH ROW EXECUTE FUNCTION retain_basic_observation()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM basic_observations) THEN
        RAISE EXCEPTION 'Cannot discard scheduled observations'; END IF; END $$""")
    op.drop_table("basic_observations")
    op.execute("DROP FUNCTION retain_basic_observation()")
