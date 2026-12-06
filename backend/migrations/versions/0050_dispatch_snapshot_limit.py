"""Purpose: carry the 21 preserved SST snapshots in a P09 dispatch.
Behavior: extend the bounded dataset array without modifying historical grant data.
Refs: main_implementation plan.md P03/P05/P09 and api design.md §17.1. Phase: P09.
"""

from alembic import op

revision = "0050_dispatch_snapshot_limit"
down_revision = "0049_companion_reply_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE federation.research_dispatches
        DROP CONSTRAINT research_dispatches_dataset_ids_check,
        ADD CONSTRAINT research_dispatches_dataset_ids_check
        CHECK (cardinality(dataset_ids) BETWEEN 1 AND 21 AND array_ndims(dataset_ids) = 1)""")


def downgrade() -> None:
    raise RuntimeError("Full-baseline dispatch history requires explicit recovery review")
