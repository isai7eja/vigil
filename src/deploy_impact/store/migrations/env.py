"""Alembic env. On Postgres an advisory lock serializes concurrent starts of api/scheduler/worker/collector."""

from alembic import context
from sqlalchemy import create_engine, text

from deploy_impact.store.db import Base

url = context.config.get_main_option("sqlalchemy.url")
if url is None:
    raise RuntimeError("alembic: sqlalchemy.url is not set")
engine = create_engine(url)
with engine.connect() as conn:
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_lock(727001)"))
    context.configure(
        connection=conn, target_metadata=Base.metadata, render_as_batch=conn.dialect.name == "sqlite"
    )
    with context.begin_transaction():
        context.run_migrations()
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_unlock(727001)"))
    conn.commit()
