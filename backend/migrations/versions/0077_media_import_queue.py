"""Record local media import delivery, retries and ownership independently of cloud receipts."""

import sqlalchemy as sa
from alembic import context, op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None


def _backfill_pending_imports() -> None:
    # This revision uses the native artifact protocol registry as it existed at upgrade time.
    sqlite = op.get_bind().dialect.name == "sqlite"
    storyboard_id = (
        "json_extract(a.input_snapshot_json, '$.context.continuity_review.storyboard_id')"
        if sqlite
        else "(a.input_snapshot_json #>> '{context,continuity_review,storyboard_id}')"
    )
    scope_run = (
        "replace(json_extract(scope.snapshot_json, '$.run_id'), '-', '')"
        if sqlite
        else "(scope.snapshot_json ->> 'run_id')"
    )
    op.execute(f"""
        INSERT INTO generation_media_imports (attempt_id, state, executions, ready_at)
        SELECT a.id, 'QUEUED', 0, COALESCE(a.finished_at, a.submitted_at)
        FROM generation_attempts a
        JOIN generation_jobs j ON j.id = a.job_id AND j.attempt_count = a.attempt_no
        WHERE a.status = 'SUCCEEDED' AND j.status = 'SUCCEEDED'
          AND j.locally_cleared_at IS NULL AND j.cancel_requested_at IS NULL
          AND a.result_json IS NOT NULL
          AND (
            (j.task_type = 'IMAGE' AND EXISTS (
                SELECT 1 FROM generation_image_imports i
                WHERE i.attempt_id = a.id AND i.output_count > (
                    SELECT count(*) FROM generation_candidates c
                    WHERE c.attempt_id = a.id AND c.source = 'GENERATED'
                )
            )) OR (
                j.task_type IN ('AUDIO', 'VIDEO') AND a.provider IN (
                    'seedance', 'cogvideo', 'wan', 'veo', 'kling', 'vidu', 'minimax_video',
                    'gemini_video', 'xai_video', 'qwen_tts', 'qwen_audio_tts', 'siliconflow_tts',
                    'openai_tts'
                ) AND (
                    NOT EXISTS (
                        SELECT 1 FROM generation_media_artifacts m WHERE m.attempt_id = a.id
                    ) OR EXISTS (
                        SELECT 1 FROM generation_media_artifacts m
                        WHERE m.attempt_id = a.id AND (
                            (j.task_type = 'VIDEO' AND {storyboard_id} IS NOT NULL
                             AND NOT EXISTS (
                                SELECT 1 FROM generation_candidates c
                                WHERE c.attempt_id = a.id AND c.ordinal = m.ordinal
                            )) OR (
                                j.task_type = 'AUDIO' AND m.file_id IS NOT NULL
                                AND EXISTS (
                                    SELECT 1 FROM audio_tts_requests t WHERE t.job_id = j.id
                                ) AND EXISTS (
                                    SELECT 1 FROM version_bindings scope
                                    JOIN workflow_runs root ON root.episode_id = j.episode_id
                                        AND CAST(root.id AS TEXT) = {scope_run}
                                    WHERE scope.project_id = j.project_id
                                      AND scope.resource_type = 'SHORT_DRAMA_MEDIA_JOB'
                                      AND scope.resource_id = j.id AND root.status = 'RUNNING'
                                ) AND NOT EXISTS (
                                    SELECT 1 FROM file_registrations f WHERE f.file_id = m.file_id
                                )
                            )
                        )
                    )
                )
            )
          )
    """)


def upgrade() -> None:
    op.create_table(
        "generation_media_imports",
        sa.Column(
            "attempt_id", sa.Uuid(), sa.ForeignKey("generation_attempts.id"), primary_key=True
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("executions", sa.Integer(), nullable=False),
        sa.Column("ready_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("token", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(64)),
        sa.CheckConstraint(
            "state IN ('QUEUED','VALIDATING','RETRY_WAIT','SUCCEEDED','FAILED','CANCELLED')",
            name="media_import_state",
        ),
        sa.CheckConstraint("executions BETWEEN 0 AND 4", name="media_import_executions"),
        sa.CheckConstraint(
            "(token IS NULL AND lease_until IS NULL AND state != 'VALIDATING') OR "
            "(token IS NOT NULL AND lease_until IS NOT NULL AND state IN ('QUEUED','VALIDATING'))",
            name="media_import_lease",
        ),
    )
    op.create_index(
        "ix_generation_media_import_ready", "generation_media_imports", ["state", "ready_at"]
    )
    _backfill_pending_imports()


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Local media import downgrade requires an online preservation check")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql("LOCK TABLE generation_media_imports IN ACCESS EXCLUSIVE MODE")
    if connection.scalar(sa.text("SELECT 1 FROM generation_media_imports LIMIT 1")):
        raise RuntimeError("Downgrading would discard persisted local media import outcomes")
    op.drop_table("generation_media_imports")
