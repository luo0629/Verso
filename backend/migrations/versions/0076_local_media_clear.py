"""Record explicit local cleanup separately from provider cancellation."""

import sqlalchemy as sa
from alembic import context, op

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None

ACTIVE = (
    "target_asset_id IS NOT NULL AND status IN "
    "('CANCEL_REQUESTED','CREATED','MANUAL_REVIEW','RECONCILING','RESULT_UNKNOWN',"
    "'RETRY_WAIT','RUNNING','SUBMITTED','SUBMITTING')"
)
ACTIVE_WITH_LOCAL_CLEAR = f"{ACTIVE} AND locally_cleared_at IS NULL"


def _begin_sqlite_write() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not context.is_offline_mode():
        driver = connection.connection.driver_connection
        if driver is not None and not driver.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")


def _create_asset_index(condition: str) -> None:
    op.create_index(
        "uq_generation_active_asset",
        "generation_jobs",
        ["target_asset_id"],
        unique=True,
        sqlite_where=sa.text(condition),
        postgresql_where=sa.text(condition),
    )


def upgrade() -> None:
    _begin_sqlite_write()
    op.add_column("generation_jobs", sa.Column("locally_cleared_at", sa.DateTime(timezone=True)))
    op.drop_index("uq_generation_active_asset", table_name="generation_jobs")
    _create_asset_index(ACTIVE_WITH_LOCAL_CLEAR)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Local media cleanup downgrade requires an online preservation check")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql("LOCK TABLE generation_jobs IN ACCESS EXCLUSIVE MODE")
    else:
        _begin_sqlite_write()
    if connection.scalar(
        sa.text("SELECT 1 FROM generation_jobs WHERE locally_cleared_at IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("Local media cleanup history exists; preserve explicit cleanup intent")
    op.drop_index("uq_generation_active_asset", table_name="generation_jobs")
    op.drop_column("generation_jobs", "locally_cleared_at")
    _create_asset_index(ACTIVE)
