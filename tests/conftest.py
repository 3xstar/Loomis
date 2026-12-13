"""Keep application settings and the shared session factory local to pytest."""

import asyncio
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


# Test modules import settings and bind the engine during collection.
_temp = TemporaryDirectory(prefix="loomis-tests-")
_root = Path(_temp.name)
_database = _root / "test.db"
_url = f"sqlite+aiosqlite:///{_database.as_posix()}"
_git_config = _root / "gitconfig"
_git_config.write_text("[user]\n\tname = Loomis Test\n\temail = test@example.invalid\n", encoding="utf-8")
_env = pytest.MonkeyPatch()
_env.setenv("DATABASE_URL", _url)
_env.setenv("LOOMIS_DATA_DIR", str(_root))
_env.setenv("GIT_CONFIG_GLOBAL", str(_git_config))
_env.setenv("GIT_CONFIG_NOSYSTEM", "1")


def pytest_unconfigure(config):
    _env.undo()
    _temp.cleanup()


@pytest.fixture(scope="session")
def schema_template():
    from backend.database.db import engine
    from backend.main import initialize_schema

    if engine.url.database != _database.as_posix():
        raise RuntimeError("Application engine was bound outside the pytest directory")

    async def initialize():
        try:
            async with engine.begin() as connection:
                await connection.run_sync(initialize_schema)
        finally:
            await engine.dispose()

    asyncio.run(initialize())
    return _database.rename(_root / "schema.db")


@pytest.fixture(autouse=True)
def isolated_database(schema_template):
    from backend.database.db import engine

    shutil.copyfile(schema_template, _database)
    yield
    asyncio.run(engine.dispose())
