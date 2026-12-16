"""One-start Windows acceptance kit: independent checkout, no install or live model."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


KIT = Path(__file__).resolve().parent
BASE = "4b4303a489e05e9334029f87bbe7bec04f15da5c"
DEFAULT_REPOS = (Path(r"D:\PROJECTS\Loomis-GameDev-Ready"), Path(r"D:\PROJECTS\Loomis"))


def git_env():
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def run(args, cwd=None, *, env=None, capture=False):
    return subprocess.run([str(value) for value in args], cwd=cwd, env=env, check=True,
                          capture_output=capture, text=capture)


def resolve_repo(explicit=None):
    for candidate in (explicit,) if explicit is not None else DEFAULT_REPOS:
        if not candidate.is_dir():
            continue
        try:
            run(["git", "-C", candidate, "cat-file", "-e", BASE + "^{commit}"], env=git_env(), capture=True)
        except subprocess.CalledProcessError:
            continue
        return candidate.resolve()
    raise RuntimeError("Не нашёл копию Loomis с коммитом 4b4303a. Укажите её через --repository.")


def prepare_checkout(kit, repo, target):
    manifest = json.loads((kit / "QA-manifest.json").read_text(encoding="utf-8"))
    bundle = kit / "Windows-QA.bundle"
    if sha256(bundle.read_bytes()).hexdigest() != manifest["sha256"]:
        raise RuntimeError("Контрольная сумма пакета не совпала. Ничего не импортировано.")
    if (manifest["base"] != BASE or not re.fullmatch(r"refs/heads/feat/loomis-[a-z0-9-]+", manifest["ref"])
            or not len(manifest["commit"]) == 40
            or any(letter not in "0123456789abcdef" for letter in manifest["commit"])):
        raise RuntimeError("Неизвестный исходный пакет Windows QA.")
    # All mutations are against a brand-new repository, never a worktree of the user's repository.
    target.mkdir()
    git = lambda *args: run(["git", "-C", target, *args], env=git_env(), capture=True)
    git("init")
    git("fetch", "--no-tags", str(repo), BASE)
    git("bundle", "verify", str(bundle))
    git("fetch", "--no-tags", str(bundle), manifest["ref"])
    sha = git("rev-parse", "FETCH_HEAD").stdout.strip()
    if sha != manifest["commit"]:
        raise RuntimeError("Импортирован не тот коммит. Сборка не запущена.")
    git("checkout", "--detach", sha)
    return sha


def confirm_network(label):
    print(f"\n{label}", flush=True)
    try:
        return input("Enter — готово, S — пропустить этот режим: ").strip().lower() != "s"
    except EOFError:
        return False


def manual_result(label):
    print(f"\n{label}", flush=True)
    while True:
        try:
            reply = input("1 - получилось, 2 - не получилось, 3 - не проверял: ").strip()
        except EOFError:
            return "SKIPPED"
        if reply in {"1", "2", "3"}:
            return {"1": "PASS", "2": "FAILED", "3": "SKIPPED"}[reply]


def check_gui_summary(report, result):
    expected = {
        "godot": {"Loomis QA Godot", "Loomis QA Godot Rev 2"},
        "roblox": {"Loomis QA Roblox", "Loomis QA Roblox Rev 2"},
    }
    complete = True
    for engine, titles in expected.items():
        records = [row for row in result["artifacts"][engine] if row["title"] in titles]
        ok = (len(records) == 2 and len({row["game_id"] for row in records}) == 1
              and {row["title"] for row in records} == titles
              and len({row["revision_id"] for row in records}) == 2)
        complete &= ok
        report(f"{engine}_original_and_revision={'PASS' if ok else 'NOT_VERIFIED'}")
    tags = ["QA Godot", "QA Godot Rev 2", "QA Roblox", "QA Roblox Rev 2",
            "QA Roblox Rev 2 [qa-advisor-level]", "QA Roblox Rev 2 [qa-advisor-playtest]"]
    calls = result["calls"]
    optional = {"QA collection", "QA Roblox collection", "QA unsupported"}
    extras = [tag for tag in calls if tag in optional]
    ok = sorted(tag for tag in calls if tag not in optional) == sorted(tags) and len(extras) == len(set(extras))
    for engine, label in (("godot", "QA collection"), ("roblox", "QA Roblox collection")):
        if label in extras:
            present = sum(
                row.get("title") == label and row.get("kind") == "collection"
                for row in result["artifacts"][engine]
            ) == 1
            report(f"gui_{engine}_collection_build={'PASS' if present else 'NOT_VERIFIED'}")
            ok &= present
    unsupported_absent = not any(
        row.get("title") == "QA unsupported" for rows in result["artifacts"].values() for row in rows
    )
    if "QA unsupported" in extras:
        report(f"gui_unsupported_no_build={'PASS' if unsupported_absent else 'NOT_VERIFIED'}")
        ok &= unsupported_absent
    report(f"gui_expected_model_calls={'PASS' if ok else 'NOT_VERIFIED'} total={len(calls)}")
    team = any(row.get("title") == "Loomis QA Roblox Rev 2"
               and row.get("team") == {"preset_id": 1, "reviewer_ids": [2, 3]} for row in result["artifacts"]["roblox"])
    report(f"gui_roblox_team={'PASS' if team else 'NOT_VERIFIED'}")
    return complete and ok and team


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, help="Local Loomis repository containing commit 4b4303a")
    parser.add_argument("--prepare-only", action="store_true", help="Only verify the bundle and independent checkout")
    parser.add_argument("--interface-only", action="store_true", help="Open the isolated Windows UI without running engine or VPN checks")
    parser.add_argument("--report", type=Path, help="Write the report at this exact path; a new file is required.")
    args = parser.parse_args()
    if not args.prepare_only and (sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}
                                 or sys.version_info[:2] != (3, 11)):
        parser.error("Для сборки нужны 64-битные Windows и Python 3.11: py -3.11.")
    if shutil.which("git") is None:
        parser.error("Не найден Git.")
    powershell = (shutil.which("powershell.exe") or shutil.which("pwsh")) if not args.prepare_only else None
    if not args.prepare_only and not powershell:
        parser.error("Не найден PowerShell.")
    output = Path(tempfile.mkdtemp(prefix="Loomis-WinQA-")).resolve()
    checkout = output / "code"
    report = args.report.resolve() if args.report else output / "QA-REPORT.txt"
    try:
        # Never overwrite an earlier report, and create it before launching child processes.
        with report.open("x", encoding="utf-8"):
            pass
    except OSError as error:
        parser.error(f"Не удалось создать отчёт: {error}")

    def record(line):
        print(line, flush=True)
        with report.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    phase = "prepare"
    try:
        record(f"LOOMIS_WINDOWS_QA {datetime.now(timezone.utc).isoformat()}")
        record("Сборка и тесты не устанавливают Loomis, не меняют исходный репозиторий и не используют реальную модель.")
        commit = prepare_checkout(KIT, resolve_repo(args.repository), checkout)
        record(f"checkout=PASS commit={commit}")
        print(f"Отдельная копия исходников (можно открыть в VS Code): {checkout}", flush=True)
        if args.prepare_only:
            return 0
        phase = "build"
        run([powershell, "-NoProfile", "-File", str(checkout / "scripts/build_installer.ps1"),
             "-Python", sys.executable], cwd=checkout)
        record("windows_build=PASS installer_created_not_run")
        builder = checkout / "build/.build-venv/Scripts/python.exe"
        phase = "game_folder_delete"
        run([builder, checkout / "scripts/check_game_folder_delete.py"], cwd=checkout)
        record("game_folder_delete=PASS disposable_workspace")
        if args.interface_only:
            phase = "test_window"
            print("Проверь окна «Создать проект» и «Создать игру». Без редактора создание игры должно блокироваться; для проверки окна ТЗ укажи установленный редактор. Запускать игру и включать VPN не нужно.", flush=True)
            run([builder, checkout / "scripts/run_windows_game_ui.py",
                 "--exe", checkout / "dist/Loomis/Loomis.exe", "--output", output], cwd=checkout)
            result = json.loads((output / "QA-GUI-RESULT.json").read_text(encoding="utf-8"))
            record(f"qa_games_dir={result['default_games_dir']}")
            record("interface_window=EXITED")
            record("editor_play_and_vpn=NOT_TESTED")
            return 0
        transport = checkout / "scripts/check_windows_build.py"
        checks_ok = True
        for key, label in (("vpn_off", "Выключи VPN, затем запустим проверку сохранения запросов."),
                           ("vpn_on", "Включи VPN, затем повторим ту же проверку.")):
            phase = key
            if not confirm_network(label):
                record(f"{key}=SKIPPED")
                continue
            try:
                run([builder, transport], cwd=checkout)
                record(f"{key}=PASS user_reported_network_mode mock_model_over_loopback")
            except (OSError, subprocess.SubprocessError) as error:
                record(f"{key}=FAILED {error}")
                checks_ok = False
        phase = "test_window"
        print("\nВ тестовом Loomis выбери Игры > Создать игру. Укажи название, дождись «Редактор найден» (или укажи путь вручную), через «Из моделей» выбери QA fixture и создай игру. ТЗ вводи в рабочем окне: Сбор ТЗ > Перейти к плану > К разработке > Собрать игру.", flush=True)
        print("Godot: ТЗ QA Godot; для доработки ТЗ QA Godot Rev 2. Проверь запуск кнопкой Loomis и F5.", flush=True)
        print("Roblox Studio: ТЗ QA Roblox; для QA Roblox Rev 2 добавь QA Level design и QA Playtest через «Из моделей».", flush=True)
        print("Не входи в свой аккаунт в тестовом Loomis и не вводи API-ключ. Затем закрой тестовое окно.", flush=True)
        run([builder, checkout / "scripts/run_windows_game_ui.py",
             "--exe", checkout / "dist/Loomis/Loomis.exe", "--output", output], cwd=checkout)
        result = json.loads((output / "QA-GUI-RESULT.json").read_text(encoding="utf-8"))
        record(f"qa_games_dir={result['default_games_dir']}")
        checks_ok &= check_gui_summary(record, result)
        record("test_window=EXITED")
        for key, label in (
            ("godot_play", "Godot: кнопка Loomis открыла проект, и в F5 удалось проверить игру?"),
            ("roblox_play", "Roblox Studio: кнопка Loomis открыла проект, и в Play удалось проверить игру?"),
        ):
            status = manual_result(label)
            record(f"{key}={status} user_reported")
            checks_ok &= status != "FAILED"
        record("real_provider=NOT_TESTED")
        return 0 if checks_ok else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        record(f"{phase}=FAILED {error}")
        return 1
    finally:
        print(f"Отчёт: {report}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
