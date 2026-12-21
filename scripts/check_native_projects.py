"""Generate disposable Unity and UE5 examples via the real local API. No editor launch or credentials."""
import argparse
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import check_game_design_transport as qa
from desktop.game_dev import DesktopGameDev
from worker.gamedev.native import ENTRY


class TestDesktop(DesktopGameDev):
    # Simulate the editor inventory only. Never open an example automatically.
    def editor_environment(self, engine):
        return {"ok": True, "found": True}

    def _installed_editor(self, engine):
        return None


def check(client, folder, engine, kind, output):
    def transport(method, suffix, data=None):
        assert (method == "POST") == (data is not None)
        return client.json(qa._ROUTE + ("/" + suffix if suffix else ""), user=qa._OWNER, body=data)

    desktop = TestDesktop(folder, None)
    game_id = desktop.create_workspace(engine + "-" + kind, engine, [1])["workspace"]["game_id"]
    revisions = []
    for brief in (("Quartz Maze", "Quartz Maze II") if kind == "collection" else ("Night Sprint", "Night Sprint II")):
        desktop.save_workspace(game_id, brief, [1])
        request_id = str(uuid4())
        desktop.plan_start(transport, game_id, dict(request_id=request_id, brief=brief, model_ids=[1]))
        plan = qa._wait_game_plan(client, qa._ROUTE + "/plan/" + game_id, request_id, "ready")
        desktop.plan_approve(transport, game_id, request_id, plan["digest"])
        options = dict(game_id=game_id, engine=engine, preset_id=1, request=brief, universal=True,
                       approved_plan=dict(request_id=request_id, digest=plan["digest"]))
        if revisions:
            options["prior_revision"] = revisions[0]["revision_id"]
        result = desktop.generate(transport, options)
        desktop = TestDesktop(folder, None)  # recover the same request after recreating the bridge
        limit = time.monotonic() + 15
        while result["state"] == "running" and time.monotonic() < limit:
            time.sleep(.08)
            result = desktop.resume_design(transport)
        if result["state"] != "ready":
            raise RuntimeError(result["state"])
        item = result["revision"]
        assert item["engine"] == engine and item.get("kind", "parkour") == kind
        assert item["playtest"] == "not_run"
        path = Path(item["project_path"])
        root = path if engine=="unity" else path.parent
        assert (root / ENTRY[engine]).is_file()
        if output and not revisions:
            shutil.copytree(root, output / (engine + "-" + kind))
        revisions.append(item)
    assert revisions[0]["title"] != revisions[1]["title"]
    assert len(desktop.history(game_id)["revisions"]) == 2
    desktop.restore_save(game_id, revisions[0]["revision_id"])
    builds = [{"engine":engine, "request_id":item["request_id"]} for item in revisions]
    stats = transport("POST", "stats/" + game_id, {"builds":builds})
    assert stats["completed_steps"] == 2
    print(engine, kind, "plan, approval, two revisions, recovery, history and stats OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New directory for four example projects")
    parser.add_argument("--broken-proxy", action="store_true")
    args = parser.parse_args()
    if args.output:
        args.output.mkdir()
    with tempfile.TemporaryDirectory(prefix="loomis-native-") as tmp:
        root = Path(tmp).resolve()
        (root / "Loomis").mkdir()
        with qa._model_double(root) as (url, cert, calls, _):
            with qa._backend([sys.executable, "-m", "backend.main"], root, root, cert,
                             secrets.token_hex(32), source=True, broken_proxy=args.broken_proxy) as client:
                qa._seed(root / "Loomis/loomis.db", url)
                for engine in ENTRY:
                    for kind in ("parkour", "collection"):
                        check(client, root / "inventory", engine, kind, args.output)
                assert len(calls) == 8
    print("LOOMIS_NATIVE_PROJECTS_OK (simulated editor inventory and local HTTPS model)")


if __name__ == "__main__":
    main()
