"""Purpose: retain the researcher's choice to allow a replacement A2A assignment.
Behavior: default to manual fallback and bound automatic reassignment to a single attempt.
Refs: main_implementation plan.md P09.3 and api design.md §17.1. Phase: P09.
"""

from alembic import op

revision = "0051_dispatch_replanning"
down_revision = "0050_dispatch_snapshot_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE federation.research_dispatches
      ADD COLUMN allow_fallback boolean NOT NULL DEFAULT false,
      ADD CONSTRAINT dispatch_one_automatic_fallback CHECK (fallback_from IS NULL OR NOT allow_fallback)""")


def downgrade() -> None:
    raise RuntimeError("Dispatch replanning history requires explicit recovery review")
