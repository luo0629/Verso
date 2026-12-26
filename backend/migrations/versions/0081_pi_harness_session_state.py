"""Keep Pi snapshots separate from frozen loop seeds and receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.add_column("agent_loops", sa.Column("session_state_json", json_type, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("agent_loops", recreate="never") as batch:
        batch.drop_column("session_state_json")
