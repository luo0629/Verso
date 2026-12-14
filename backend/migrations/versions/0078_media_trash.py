"""Recoverable removals from project media catalogues."""

import sqlalchemy as sa
from alembic import context, op

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_trash",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("visual_assets.id"), unique=True),
        sa.Column("version_id", sa.Uuid(), sa.ForeignKey("asset_versions.id"), unique=True),
        sa.Column("removed_by", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("(asset_id IS NULL) <> (version_id IS NULL)", name="one_media_target"),
    )
    op.create_index("ix_media_trash_project_id", "media_trash", ["project_id"])


def downgrade() -> None:
    if context.is_offline_mode() or op.get_bind().scalar(
        sa.text("SELECT 1 FROM media_trash LIMIT 1")
    ):
        raise RuntimeError("Restore recycled media before downgrading the catalogue")
    op.drop_table("media_trash")
