"""scope columns: jobs.app, events.cluster (+ indexes), with backfill

Revision ID: 0002
Revises: 0001

Backfill: jobs.app = deployment (decision 0013); jobs.cluster and events.cluster = the running service's
cluster name (passed by `service.migrate()` as the `deploy_impact.cluster` option), else the most common
non-null jobs.cluster, else "unknown".
"""

import sqlalchemy as sa
from alembic import context, op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _cluster(bind: sa.engine.Connection) -> str:
    opt = context.config.get_main_option("deploy_impact.cluster")
    if opt:
        return opt
    row = bind.execute(
        sa.text(
            "SELECT cluster FROM jobs WHERE cluster IS NOT NULL GROUP BY cluster ORDER BY count(*) DESC LIMIT 1"
        )
    ).first()
    return str(row[0]) if row else "unknown"


def upgrade() -> None:
    with op.batch_alter_table("jobs") as b:
        b.add_column(sa.Column("app", sa.String(length=253), nullable=True))
        b.create_index("ix_jobs_scope", ["cluster", "namespace", "app"])
    with op.batch_alter_table("events") as b:
        b.add_column(sa.Column("cluster", sa.String(length=128), nullable=True))
        b.create_index("ix_events_scope", ["cluster", "namespace", "deployment"])
    bind = op.get_bind()
    cluster = _cluster(bind)
    bind.execute(sa.text("UPDATE jobs SET app = deployment WHERE app IS NULL AND deployment IS NOT NULL"))
    bind.execute(sa.text("UPDATE jobs SET cluster = :c WHERE cluster IS NULL"), {"c": cluster})
    bind.execute(sa.text("UPDATE events SET cluster = :c WHERE cluster IS NULL"), {"c": cluster})


def downgrade() -> None:
    with op.batch_alter_table("events") as b:
        b.drop_index("ix_events_scope")
        b.drop_column("cluster")
    with op.batch_alter_table("jobs") as b:
        b.drop_index("ix_jobs_scope")
        b.drop_column("app")
