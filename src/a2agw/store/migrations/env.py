"""Alembic environment: runs on the connection passed in by ``a2agw.store.db.upgrade``."""

from alembic import context

from a2agw.store.models import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
with context.begin_transaction():
    context.run_migrations()
