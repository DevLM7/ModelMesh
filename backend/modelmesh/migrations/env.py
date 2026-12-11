"""Run ModelMesh schema migrations under the configured async engine."""

import asyncio

from alembic import context
from modelmesh.config import Settings
from modelmesh.database import Base
from sqlalchemy.ext.asyncio import create_async_engine


def include_name(name, kind, parent_names):
    return kind != "table" or name != "semantic_cache"


def apply(connection):
    context.configure(
        connection=connection, target_metadata=Base.metadata, include_name=include_name
    )
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine = create_async_engine(Settings().database_url)
    async with engine.connect() as connection:
        await connection.run_sync(apply)
    await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url=Settings().database_url, target_metadata=Base.metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
