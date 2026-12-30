"""Alembic environment. Its own version table: the database may be shared with another app."""

from alembic import context

context.configure(
    connection=context.config.attributes["connection"], version_table="agent_state_version"
)
with context.begin_transaction():
    context.run_migrations()
