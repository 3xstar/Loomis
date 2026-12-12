import asyncio
from unittest.mock import AsyncMock

import pytest

from worker.git_bridge import GitBridge


@pytest.mark.parametrize(("subject", "expected"), [
    ("feat: добавлены хранилище SQLite и маршруты API", "feat: добавлены хранилище SQLite и маршруты API"),
    ("chore: контрольная точка 1/5", "feat: добавлены storage.py, routes.py"),
    ("feat: добавлены маршруты API (checkpoint 1/5)", "feat: добавлены storage.py, routes.py"),
    ("feat: добавлены маршруты API через test-agent", "feat: добавлены storage.py, routes.py"),
    ("feat: добавлены маршруты API 🚀", "feat: добавлены маршруты API"),
    (None, "feat: добавлены storage.py, routes.py"),
])
@pytest.mark.parametrize("final", [False, True])
def test_fixed_commit_subject(tmp_path, subject, expected, final):
    async def run():
        bridge = GitBridge(tmp_path, 1)
        bridge.system_git = AsyncMock(return_value=None)
        await bridge.initialize()
        baseline = await bridge.work_tree()
        paths = ["storage.py", "routes.py"]
        for path in paths:
            (tmp_path / path).write_text("pass", encoding="utf-8")
        results = await bridge.step_results(baseline, paths, {})
        assert await bridge.commit(
            subject, forbidden_names=("test-agent",), fixed_count=True, final=final,
            checkpoint="baseline", results={path: results[path] for path in paths},
        )
        message = await bridge.git("log", "-1", "--format=%B")
        assert message.strip() == f"{expected}\n\nLoomis-Checkpoint: baseline"

    asyncio.run(run())
