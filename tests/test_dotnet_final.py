"""Final checks for a desktop WPF project. No API billing or database execution."""
import asyncio
import os
import shutil
from unittest.mock import AsyncMock

import pytest

from worker import dotnet_check as sdk
from worker.quality_gate import matrix_status, verify_workspace, quality_matrix, workspace_snapshot


def put(root, name, text="data"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def stock(root):
    put(root, "src/Мой склад/Stock.csproj", '<Project Sdk="Microsoft.NET.Sdk"/>')
    put(root, "src/Мой склад/App.xaml.cs")
    put(root, "database/schema.sql")
    put(root, "src/Мой склад/obj/project.assets.json", "old")
    put(root, ".loomis/private", "do not copy")


@pytest.mark.parametrize("outcome", ["yes", "no", "later", "edited", "failure", "missing"])
def test_wpf_review(tmp_path, monkeypatch, outcome):
    stock(tmp_path)
    decisions = []
    calls = []

    async def review(kind, text):
        decisions.append(kind)
        if kind == "sql_review":
            assert "schema.sql" in text
            if outcome == "edited":
                put(tmp_path, "database/schema.sql", "changed")
            return outcome != "later"
        return outcome != "no"

    async def run(argv, *, directory, **kw):
        calls.append(argv)
        assert directory != tmp_path and not (directory / ".loomis").exists()
        assert argv == ("host-dotnet", "build", "./src/Мой склад/Stock.csproj", "--nologo")
        assert (directory / argv[2]).is_file()
        assert not (directory / "src/Мой склад/obj").exists()
        put(directory, "src/Мой склад/obj/project.assets.json", "new")
        return (1, "compiler error", "") if outcome == "failure" else (0, "OK", "")

    probe = AsyncMock(return_value="host-dotnet")
    if outcome == "missing":
        probe.side_effect = FileNotFoundError("missing SDK")
    monkeypatch.setattr(sdk, "sdk", probe)
    monkeypatch.setattr(sdk, "run_process", run)
    records = []
    command, error = asyncio.run(verify_workspace(None, tmp_path, 20, results=records, project_review=review))
    assert bool(error) == (outcome != "yes")
    assert len(calls) == int(outcome not in {"missing", "no"})
    assert matrix_status(records) == {"yes": "passed", "failure": "failed", "missing": "unavailable"}.get(outcome, "not_run")
    if outcome == "missing":
        assert not decisions and records[0]["missing_tool"] == "dotnet"
    elif outcome in {"no", "failure"}:
        assert decisions == ["dotnet_build"]
    else:
        assert decisions == ["dotnet_build", "sql_review"]
    if outcome == "yes":
        assert records[-1]["evidence"] == "user_confirmed" and "пользователь" in command
    assert (tmp_path / "src/Мой склад/obj/project.assets.json").read_text() == "old"


def test_manual_stock_run_during_sql_review(tmp_path, monkeypatch):
    stock(tmp_path)
    other = put(tmp_path, "tools/bin/input.txt", "keep")
    monkeypatch.setattr(sdk, "sdk", AsyncMock(return_value="dotnet"))
    monkeypatch.setattr(sdk, "build", AsyncMock(return_value=(0, "OK", "")))

    async def review(kind, prompt):
        if kind == "sql_review":
            put(tmp_path, "src/Мой склад/bin/Release/Stock.dll")
            put(tmp_path, "src/Мой склад/obj/project.assets.json", "restored")
        return True

    before = workspace_snapshot(tmp_path)
    results = []
    _, error = asyncio.run(verify_workspace(None, tmp_path, 20, project_review=review, results=results))
    assert not error, error
    assert matrix_status(results) == "passed"
    assert workspace_snapshot(tmp_path) == before
    other.write_bytes(b"changed")
    assert workspace_snapshot(tmp_path) != before


def test_matrix_keeps_uncovered_files_and_checks_all_projects(tmp_path):
    names = ["src/Demo/App.cs", "src/Demo/Demo.csproj", "src/Other/Other.CSPROJ", "outside.cs",
             "src/Demo/obj/temp.csproj", "db/items.sql"]
    checks = quality_matrix(tmp_path, None, names)
    assert [files for _, _, scope, files in checks if scope == "dotnet_build"] == [
        ["src/Demo/Demo.csproj"], ["src/Other/Other.CSPROJ"]]
    assert [files for _, _, scope, files in checks if scope == "missing_check"] == [["outside.cs"]]
    assert checks[-1][2:] == ("sql_review", ["db/items.sql"])
    explicit = quality_matrix(tmp_path, "dotnet build", names)
    assert explicit[-1][2] == "sql_review"


@pytest.mark.skipif(os.name != "nt" or not shutil.which("dotnet"), reason="Requires Windows with .NET SDK")
def test_windows_real_wpf_verification(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setenv("DOTNET_CLI_HOME", str(tmp_path.parent / "sdk-home"))
    monkeypatch.setenv("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE", "1")
    put(tmp_path, "NuGet.Config", '<configuration><packageSources><clear/></packageSources></configuration>')
    subprocess.run(["dotnet", "new", "wpf", "--no-restore", "-o", "src/Stock"], cwd=tmp_path, check=True, timeout=90)
    before = workspace_snapshot(tmp_path)
    records = []
    _, error = asyncio.run(verify_workspace(None, tmp_path, 120, results=records, project_review=AsyncMock(return_value=True)))
    assert not error, error
    assert matrix_status(records) == "passed" and records[0]["scope"] == "dotnet_build"
    assert workspace_snapshot(tmp_path) == before


@pytest.mark.parametrize("diagnostic", ["NU1301", "NETSDK1045"])
def test_wpf_infrastructure_does_not_trigger_paid_code_repair(tmp_path, monkeypatch, diagnostic):
    stock(tmp_path)
    monkeypatch.setattr(sdk, "sdk", AsyncMock(return_value="dotnet"))
    monkeypatch.setattr(sdk, "build", AsyncMock(return_value=(1, "", f"error {diagnostic}: private URL")))
    review = AsyncMock(return_value=True)
    records = []
    _, error = asyncio.run(verify_workspace(None, tmp_path, 20, results=records, project_review=review))
    assert matrix_status(records) == "unavailable"
    assert diagnostic in error and "private URL" not in error
    assert review.await_count == 1


@pytest.mark.skipif(os.name != "nt" or os.getenv("LOOMIS_BETA_LOCALDB") != "1",
                    reason="Opt in with LOOMIS_BETA_LOCALDB=1 on Windows with SQL Server LocalDB")
def test_windows_sqlcmd_localdb(tmp_path):
    """No user tables, credentials or permanent schema changes. A fresh session owns #Stock."""
    from worker.adapters.api_adapter import run_agent_command

    assert shutil.which("sqlcmd"), "Install sqlcmd before running the LocalDB test"
    put(tmp_path, "probe.sql", """
SET NOCOUNT ON;
SET XACT_ABORT ON;
CREATE TABLE #Stock (Id int PRIMARY KEY, Quantity int NOT NULL);
INSERT INTO #Stock VALUES (1, 7);
BEGIN TRANSACTION;
UPDATE #Stock SET Quantity = Quantity - 2 WHERE Id = 1;
IF (SELECT Quantity FROM #Stock WHERE Id = 1) <> 5 THROW 50000, 'bad quantity', 1;
ROLLBACK TRANSACTION;
IF (SELECT Quantity FROM #Stock WHERE Id = 1) <> 7 THROW 50001, 'bad rollback', 1;
SELECT 'LOOMIS_STOCK_OK';
""")
    command = r'sqlcmd -S "(localdb)\MSSQLLocalDB" -E -C -b -l 8 -t 10 -d tempdb -i probe.sql'
    result = asyncio.run(run_agent_command(tmp_path, command, tool_path_source=AsyncMock(return_value={})))
    assert result.startswith("Exit code 0") and "LOOMIS_STOCK_OK" in result


def test_changed_during_build_approval_cannot_run(tmp_path, monkeypatch):
    stock(tmp_path)
    monkeypatch.setattr(sdk, "sdk", AsyncMock(return_value="dotnet"))
    build = AsyncMock()
    monkeypatch.setattr(sdk, "build", build)

    async def review(kind, text):
        put(tmp_path, "src/Мой склад/Stock.csproj", "user edit")
        return True

    records = []
    _, error = asyncio.run(verify_workspace(None, tmp_path, 20, results=records, project_review=review))
    assert "изменились" in error and matrix_status(records) == "not_run"
    build.assert_not_awaited()
    assert (tmp_path / "src/Мой склад/Stock.csproj").read_text() == "user edit"
