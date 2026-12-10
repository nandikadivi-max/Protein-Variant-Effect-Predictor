"""At most one queued or running job per protein and model.

JobService already returns a live job instead of starting a second one, but
that is a read followed by a write. Two requests arriving within the same few
milliseconds both read "nothing running" and both enqueue, and the worker
then scores the same protein twice for byte-identical results. A partial
unique index makes the database the arbiter: the second insert fails, and
the service hands back the job that won.

Partial, not a plain unique constraint, because finished jobs must be free to
repeat: the cached path writes a completed row per request, and a protein
that failed can be submitted again.

Any rows that would already violate the index are marked abandoned first,
keeping the newest, so the index cannot fail to build halfway through a
deploy. At the time of writing there were none.

Revision ID: 0005_one_live_job_per_protein
Revises: 0004_structures_per_provider
"""

from alembic import op

revision = "0005_one_live_job_per_protein"
down_revision = "0004_structures_per_provider"
branch_labels = None
depends_on = None

INDEX = "uq_jobs_one_live_per_protein"


def upgrade() -> None:
    op.execute(
        """
        UPDATE jobs
        SET status = 'error',
            error = 'Abandoned: superseded by a newer job for the same protein.',
            finished_at = now()
        WHERE status IN ('queued', 'running')
          AND job_id NOT IN (
              SELECT DISTINCT ON (sequence_hash, model_id) job_id
              FROM jobs
              WHERE status IN ('queued', 'running')
              ORDER BY sequence_hash, model_id, created_at DESC
          )
        """
    )
    op.create_index(
        INDEX,
        "jobs",
        ["sequence_hash", "model_id"],
        unique=True,
        postgresql_where="status IN ('queued', 'running')",
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="jobs")
