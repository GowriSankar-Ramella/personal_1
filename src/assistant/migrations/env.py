"""Alembic runs this file for every migration command.

Inside the app, db.migrate() passes an open connection in config.attributes.
From the command line (`alembic upgrade head`), we open the database that the
current settings point to.
"""
from alembic import context

from assistant.models import Base

target_metadata = Base.metadata


def run(connection) -> None:
    # render_as_batch: SQLite cannot ALTER most things in place, so Alembic
    # rebuilds the table ("batch mode") when a column must be dropped/changed.
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


connection = context.config.attributes.get("connection")
if connection is not None:
    run(connection)
else:
    from assistant.config import load_settings
    from assistant.db import make_engine

    with make_engine(load_settings().db_file).begin() as conn:
        run(conn)
