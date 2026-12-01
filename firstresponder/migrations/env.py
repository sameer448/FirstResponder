"""Alembic environment. Migrations run through firstresponder.migrate, which
passes in an open connection; to create a new migration, see CONTRIBUTING in the README."""

from alembic import context

from firstresponder.db import Base

connection = context.config.attributes.get("connection")
if connection is None:
    raise RuntimeError("Run migrations through firstresponder.migrate.upgrade(engine)")

context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
with context.begin_transaction():
    context.run_migrations()
