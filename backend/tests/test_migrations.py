import os
import subprocess
import sys

import pytest
from modelmesh.database import Database
from sqlalchemy import inspect


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
async def test_upgrade_check_and_downgrade(tmp_path, kind):
    url = "sqlite+aiosqlite:///" + (tmp_path / "migrations.db").as_posix()
    if kind == "postgres":
        url = os.getenv("MM_TEST_DATABASE_URL")
        if not url:
            pytest.skip("MM_TEST_DATABASE_URL is required for PostgreSQL integration")
    env = {
        **os.environ,
        "MM_ENV": "test",
        "MM_DEMO": "false",
        "MM_DATABASE_URL": url,
        "MM_SECRET": "test-migration-secret-not-for-deploy",
        "MM_ADMIN_PASSWORD": "migration-test-password",
    }

    def alembic(*args):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *args], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stdout + result.stderr

    alembic("upgrade", "head")
    alembic("check")
    db = Database(url)
    try:
        async with db.engine.connect() as conn:
            names = await conn.run_sync(lambda connection: inspect(connection).get_table_names())
        assert {
            "access_keys",
            "attempts",
            "requests",
            "tenants",
            "catalog",
            "audit_events",
            "benchmark_jobs",
            "benchmark_checkpoints",
            "request_contents",
        } <= set(names)
    finally:
        await db.engine.dispose()
        alembic("downgrade", "base")
