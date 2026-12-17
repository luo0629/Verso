"""Keep nonnegative clip ordinals independent of the number of shots."""

import sqlalchemy as sa
from alembic import context, op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None


def _replace_ordinal_check(expression: str) -> None:
    connection = op.get_bind()
    triggers = []
    if connection.dialect.name == "sqlite":
        # SQLite rebuilds the table. Preserve both attached guards and guards on
        # other tables which must resolve timeline_clips during the rename.
        triggers = connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND "
            "(tbl_name='timeline_clips' OR instr(lower(sql), 'timeline_clips') > 0) "
            "ORDER BY rowid"
        ).all()
        for name, _ in triggers:
            identifier = connection.dialect.identifier_preparer.quote(name)
            connection.exec_driver_sql(f"DROP TRIGGER {identifier}")
    with op.batch_alter_table("timeline_clips") as batch:
        batch.drop_constraint("timeline_clip_ordinal", type_="check")
        batch.create_check_constraint("timeline_clip_ordinal", expression)
    for _, statement in triggers:
        connection.exec_driver_sql(statement)


def upgrade() -> None:
    _replace_ordinal_check("ordinal >= 0")


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Downgrade requires checking stored timeline clips")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE timeline_clips IN ACCESS EXCLUSIVE MODE")
    if connection.scalar(sa.text("SELECT 1 FROM timeline_clips WHERE ordinal >= 256 LIMIT 1")):
        raise RuntimeError("Cannot downgrade without discarding timeline clips")
    _replace_ordinal_check("ordinal >= 0 AND ordinal < 256")
