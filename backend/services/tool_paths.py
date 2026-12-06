from sqlalchemy import select

from backend.database.db import async_session_factory
from backend.database.models import HostToolPath
from worker.tools import legacy_tool_paths


async def saved_tool_paths():
    async with async_session_factory() as session:
        paths = await session.execute(select(HostToolPath.tool, HostToolPath.path))
        return {**legacy_tool_paths(), **dict(paths.all())}
