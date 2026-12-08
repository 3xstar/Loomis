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
    bridge = GitBridge(tmp_path, 1)
    bridge.git = AsyncMock(return_value="A\0storage.py\0A\0routes.py\0")
    bridge.write_commit = AsyncMock()

    assert asyncio.run(bridge.commit(
        subject, forbidden_names=("test-agent",), fixed_count=True, final=final, checkpoint="baseline",
    ))

    bridge.write_commit.assert_awaited_once_with(
        "commit", "--allow-empty", "-m", expected, "-m", "Loomis-Checkpoint: baseline",
    )
