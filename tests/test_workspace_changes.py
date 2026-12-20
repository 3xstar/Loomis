import asyncio
import json

import pytest
from dulwich.repo import Repo

from backend.core import orchestrator as core
from test_first_step import desktop, write, call
from worker.git_embedded import tree_files
from worker.workspace_changes import merge_text, WorkspaceChanges

NAME = "src/Product.cs"
BASE = "class Product {\n    int Id = 1;\n    int Count = 2;\n    int Price = 3;\n}\n"
OWNER = BASE.replace("Id = 1", "Id = 77")
AGENT = BASE.replace("Price = 3", "Price = 55")
BOTH = OWNER.replace("Price = 3", "Price = 55")


@pytest.mark.parametrize("old,live,proposal,expected", [
    (BASE, OWNER, AGENT, BOTH), (BASE, OWNER, OWNER, OWNER),
    (BASE, OWNER, BASE.replace("1", "8"), None), (BASE, OWNER, BASE, None),
    (BASE, OWNER.replace("\n", "\r\n"), AGENT, BOTH.replace("\n", "\r\n")),
    (BASE, OWNER, "\x00", None), (BASE, "", AGENT, None),
    ("a\nb\nc\n", "a\nx\nb\nc\n", "a\ny\nb\nc\n", None),
])
def test_local_merge(old, live, proposal, expected):
    value = merge_text(old.encode(), live.encode(), proposal.encode())
    assert value == (expected.encode() if expected is not None else None)


async def prepare(d, monkeypatch, *, uncommitted=False):
    monkeypatch.setattr(core, "autonomous_desktop", lambda p: True)
    d.project.plan_content = ("- [loomis] @Builder | src/Product.cs | Создать товар\n"
                              "- [loomis] @Builder | - | Изменить стоимость товара")
    d.project.auto_commit = not uncommitted
    await d.start(False)
    await d.run(write(NAME, BASE))
    assert d.runtime.plan_step == 1, d.engine.status.await_args
    d.runtime.recovery = None
    d.runtime.handoff = None
    await d.engine.begin_turn(d.project, d.runtime, "turn")
    return d.tmp_path / NAME


@pytest.mark.parametrize("when", ["before", "during", "overlap", "repeat", "no_commit"])
def test_work_around_an_owner_change(desktop, monkeypatch, when):
    d = desktop

    async def run():
        path = await prepare(d, monkeypatch, uncommitted=when == "no_commit")
        if when in {"before", "no_commit"}:
            path.write_bytes(OWNER.encode())

        def change():
            if when not in {"before", "no_commit"}:
                path.write_bytes(OWNER.encode())
            if when in {"repeat", "overlap"}:
                return write(NAME, BASE.replace("Id = 1", "Id = 3"))
            return call("edit_file", path=NAME, old_text="Price = 3", new_text="Price = 55")

        retry = []
        if when in {"repeat", "overlap"}:
            retry = ["Сделано: первая правка.", write(NAME, BASE if when == "repeat" else BOTH)]
        await d.run(change, *retry)
        if when == "repeat":
            assert d.engine.status.await_args.kwargs["pause_code"] == "workspace_conflict"
            assert path.read_text() == OWNER
            return
        assert d.runtime.plan_step == 2, d.engine.status.await_args
        assert path.read_text() == BOTH
        assert NAME not in d.runtime.pending_files
        if when != "no_commit":
            with Repo(d.tmp_path) as repo:
                files = tree_files(repo, "HEAD")
                assert repo[files[NAME][1].encode()].data == BASE.encode()
        state = json.loads(json.dumps(d.runtime.snapshot()))
        resumed = core.Runtime()
        resumed.restore(core.Project(turn_state=state))
        assert resumed.owner_bases == d.runtime.owner_bases and NAME in resumed.owner_bases
        assert any(p.read_bytes() == OWNER.encode() for p in d.tmp_path.glob(".git/loomis-edits-*/owner/" + NAME))
        if retry:
            assert any(p.read_text() == BASE.replace("Id = 1", "Id = 3")
                       for p in d.tmp_path.glob(".git/loomis-edits-*/proposal/" + NAME))

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["deleted", "renamed", "replaced", "staged", "optional", "requested", "during",
                                  "pending", "preexisting", "compiler"])
def test_required_deletion_and_exceptions(desktop, monkeypatch, mode):
    d = desktop

    async def run():
        path = await prepare(d, monkeypatch, uncommitted=mode == "pending")
        if mode == "during":
            def concurrent():
                path.unlink()
                return write("README.md", "doc")
            await d.run(concurrent)
            assert path.read_text() == BASE
            assert d.runtime.plan_step == 2
            return
        if mode == "renamed":
            path.rename(path.with_name("Moved.cs"))
        elif mode == "replaced":
            path.write_text(OWNER)
        elif mode == "staged":
            await d.bridge.git("rm", "--", NAME)
        else:
            path.unlink()
        steps = core.scheduled_steps(d.project.plan_content)
        if mode in {"optional", "compiler"}:
            steps = [("Builder", "-", "Каркас"), steps[1]]
        if mode == "requested":
            steps = [steps[0], ("Builder", "-", "Переименовать файл")]
        if mode == "preexisting":
            d.runtime.review_base = await d.bridge.head()
        adapt = WorkspaceChanges(d.bridge, d.runtime, steps)
        restored = await adapt.refresh(feedback="CS0246 Product" if mode == "compiler" else "")
        if mode in {"deleted", "pending", "compiler"}:
            assert restored and path.read_text() == BASE
            assert not await adapt.refresh()
        elif mode == "replaced":
            assert not restored and path.read_text() == OWNER
        else:
            assert not restored and not path.exists()
            if mode == "renamed":
                assert path.with_name("Moved.cs").read_text() == BASE

    asyncio.run(run())
