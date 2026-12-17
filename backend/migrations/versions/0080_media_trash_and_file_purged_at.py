"""Keep immutable file receipts and allow only a one-way physical purge stamp."""

import sqlalchemy as sa
from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None

# Entity.updated_at is maintained by SQLAlchemy on the same transition.
RECEIPT = (
    "id",
    "created_at",
    "project_id",
    "asset_version_id",
    "storage_backend",
    "bucket",
    "object_key",
    "checksum",
    "byte_size",
    "media_type",
    "original_name",
    "source_note",
    "rights_note",
    "rights_confirmed",
    "created_by",
)


def upgrade() -> None:
    for table in ("media_trash", "stored_files"):
        op.add_column(table, sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True))

    sqlite = op.get_bind().dialect.name == "sqlite"
    differs = "IS NOT" if sqlite else "IS DISTINCT FROM"
    changes = " OR ".join(f"OLD.{column} {differs} NEW.{column}" for column in RECEIPT)
    invalid = f"OLD.purged_at IS NOT NULL OR NEW.purged_at IS NULL OR {changes}"
    if sqlite:
        op.execute("DROP TRIGGER immutable_stored_files_update")
        op.execute(f"""CREATE TRIGGER immutable_stored_files_update BEFORE UPDATE ON stored_files
            WHEN {invalid}
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_HISTORY: stored_files'); END""")
    else:
        # The guard function also protects other tables. Narrow only this trigger.
        op.execute("DROP TRIGGER immutable_stored_files_write ON stored_files")
        op.execute("""CREATE TRIGGER immutable_stored_files_delete BEFORE DELETE ON stored_files
            FOR EACH ROW EXECUTE FUNCTION immutable_stored_files_guard()""")
        op.execute(f"""CREATE TRIGGER immutable_stored_files_update BEFORE UPDATE ON stored_files
            FOR EACH ROW WHEN ({invalid}) EXECUTE FUNCTION immutable_stored_files_guard()""")


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("DROP TRIGGER immutable_stored_files_update")
        op.execute("""CREATE TRIGGER immutable_stored_files_update BEFORE UPDATE ON stored_files
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_HISTORY: stored_files'); END""")
    else:
        op.execute("DROP TRIGGER immutable_stored_files_update ON stored_files")
        op.execute("DROP TRIGGER immutable_stored_files_delete ON stored_files")
        op.execute("""CREATE TRIGGER immutable_stored_files_write BEFORE UPDATE OR DELETE
            ON stored_files FOR EACH ROW EXECUTE FUNCTION immutable_stored_files_guard()""")
    for table in ("stored_files", "media_trash"):
        # Native DROP COLUMN keeps the SQLite receipt guards and referencing triggers intact.
        with op.batch_alter_table(table, recreate="never") as batch:
            batch.drop_column("purged_at")
