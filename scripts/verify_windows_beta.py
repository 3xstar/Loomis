"""Run the offline Windows beta checks on a disposable account, never the live app."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {"test_windows_wpf_template_without_restore", "test_windows_real_wpf_verification",
            "test_slow_but_valid_tools_after_chat"}
SUITE = [
    "tests/test_slow_probe.py", "tests/test_first_step.py", "tests/test_first_step_tools.py", "tests/test_dotnet_final.py",
    "tests/test_inventory_beta.py", "tests/test_git_index_content.py", "tests/test_step_batch.py",
    "tests/test_workspace_preservation.py", "tests/test_publication_recovery.py",
    "tests/test_model_tool_check.py", "tests/test_beta_profile.py", "tests/test_windows_package_qa.py",
    "tests/test_windows_qa_handoff.py", "tests/test_relay_release_guards.py",
]


def check_results(path, localdb):
    required = REQUIRED | ({"test_windows_sqlcmd_localdb"} if localdb else set())
    cases = list(ElementTree.parse(path).iter("testcase"))
    passed = {case.get("name") for case in cases if not any(
        case.find(tag) is not None for tag in ("skipped", "failure", "error"))}
    if missing := required - passed:
        raise RuntimeError("Missing or incomplete Windows checks: " + ", ".join(sorted(missing)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--localdb", action="store_true", help="Run the temporary-table check on local MSSQLLocalDB")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.maxsize <= 2**32 or sys.version_info[:2] != (3, 11):
        parser.error("Use Windows x64 and a Python 3.11 test environment")
    if not shutil.which("dotnet") or (args.localdb and not shutil.which("sqlcmd")):
        parser.error("Install the .NET SDK and, for --localdb, sqlcmd")
    with tempfile.TemporaryDirectory(prefix="loomis-beta-") as directory:
        root = Path(directory)
        report = root / "checks.xml"
        env = dict(os.environ, LOOMIS_SLOW_PROBE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1",
                   LOOMIS_BETA_LOCALDB="1" if args.localdb else "0",
                   DOTNET_CLI_HOME=str(root), DOTNET_CLI_TELEMETRY_OPTOUT="1",
                   HF_HUB_OFFLINE="1", LOOMIS_RELAY_URL="http://127.0.0.1:1")
        env.pop("PYTEST_ADDOPTS", None)
        subprocess.run(["dotnet", "--list-sdks"], check=True, env=env)
        subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rs",
                        "--tb=short", "--junitxml", str(report), *SUITE], cwd=ROOT, env=env, check=True)
        check_results(report, args.localdb)
    print("Source checks passed. LocalDB: " + ("passed" if args.localdb else "NOT TESTED"))
    print("The packaged EXE still requires a separate launch and acceptance test.")


if __name__ == "__main__":
    main()
