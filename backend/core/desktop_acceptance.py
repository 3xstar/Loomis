"""Route a stalled Windows acceptance check back to the host that can run it."""
import re
from pathlib import Path

from worker import diagnostic_files
from worker.quality_gate import matrix_status, workspace_snapshot
from .council import scheduled_steps


# Never turn an implementation step, a requested independent review or a
# concrete application failure into a successful build-only result.
_CHECK = re.compile(r"^\s*(?:финальн\w+\s+|итогов\w+\s+)?(?:при[её]мка|проверка|проверить|проверь)\b", re.I)
_IMPLEMENT = re.compile(
    r"\b(?:добав|созда|реализ|доработ|перепиш|разработ|внедр|напис|замен|удал|рефактор|настрои|"
    r"обнови|измени|исправ|устран)\w*", re.I,
)
_EXTERNAL = re.compile(
    r"(?:SQL\s*Server|LocalDB|sqlcmd|экземпляр\w*|GitHub|скриншот\w*|снимк\w* экрана|автор(?:а|е|ство|ства)?\b|"
    r"интерактивн\w* (?:сеанс|рабоч|интерфейс)|графическ\w* интерфейс)", re.I,
)
_DEFECT = re.compile(
    r"\b(?:ошиб\w*|дефект\w*|сбой\w*|падает|исключени\w*|неверн\w*|нарушен\w*|"
    r"не\s+собира\w*|потер\w*\s+данн\w*|искаж\w*|некоррект\w*|не\s+(?:работает|сохраняет|реализован\w*|проход\w*|прош\w*)|"
    r"fail(?:ed|ure)?|error|bug|(?:CS|MSB|NETSDK)\d+)\b", re.I,
)
_OWNER = re.compile(r"\b(?:автор(?:а|е|ство|ства)?\b|скриншот\w*|снимк\w* экрана|профил\w* GitHub)\b", re.I)


def acceptance_step(project, steps, index):
    if (not steps or index < 1 or index != len(steps) - 1 or project.separate_review
            or steps[index][1] != "-"):
        return False
    task = steps[index][2]
    # A conditional request to repair findings is served by the existing
    # quality-repair loop. Named defects still need their implementation turn.
    task = re.sub(r"\b(?:устранить|исправить)\s+(?:выявленные|найденные|обнаруженные)\s+"
                  r"(?:дефекты|ошибки|недостатки)\b", "", task, flags=re.I)
    return bool(_CHECK.search(task) and re.search(r"\b(?:dotnet|WPF|сборк\w*)\b", task, re.I)
                and re.search(r"\b(?:sqlcmd|SQL|LocalDB|баз\w*|БД)\b", task, re.I)
                and not _IMPLEMENT.search(task))


def has_defect(text):
    # The sandbox often embeds "Tool error: Tool not found: uname" in a
    # continuation. A failed shell probe says nothing about application code.
    text = re.sub(r"Tool error: Tool not found: (?:uname|command)\b", "", text)
    return bool(_DEFECT.search(text))


def acceptance_impasse(text, stalled):
    blocked = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*(.+)$", text)
    if blocked:
        return external_block(blocked[1]) and not has_defect(text)
    return bool(stalled and not has_defect(text) and re.search(r"(?m)^STEP_CONTINUE:", text))


def readme_ready(workspace, path, text, stalled):
    blocked = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*(.+)$", text)
    if blocked:
        if not owner_metadata(blocked[1]):
            return False
    elif not stalled or not re.search(r"(?m)^STEP_CONTINUE:", text):
        return False
    target = workspace / path
    if (target.resolve() != target or not target.is_file() or target.stat().st_size > 1024 ** 2
            or has_defect(text)):
        return False
    doc = target.read_text(encoding="utf-8-sig", errors="replace")
    return bool(_OWNER.search(doc) and re.search(r"\bdotnet\s+(?:build|run)\b", doc, re.I)
                and re.search(r"\b(?:SQL Server|sqlcmd|LocalDB)\b", doc, re.I))


def external_block(reason):
    missing = re.search(
        r"отсутств|недоступ|нет\s|не\s+(?:доступ|удалось|предостав|задан|подтвержд|настро|найден)|"
        r"невозможно|не могу|не хватает|unavailable|not available|not found", reason, re.I,
    )
    if re.search(r"\[input\]|парол|секрет|ключ|отклонил вход|логин|уч[её]тн|строк\w* подключени", reason, re.I):
        return False
    return bool(missing and _EXTERNAL.search(reason) and not has_defect(reason))


def owner_metadata(reason):
    return bool(_OWNER.search(reason) and not _DEFECT.search(reason)
                and not re.search(r"парол|секрет|ключ|подключени|требован|доступ к|решени", reason, re.I))


def diagnostic_resume(project, workspace):
    """Recognize the old pause before resuming a dedicated local acceptance step."""
    name = diagnostic_files.paused_output(project)
    if not name:
        return False
    state = project.turn_state
    recovery = state["recovery"]
    steps = scheduled_steps(project.plan_content or "")
    return (not recovery.get("pivot") and not recovery.get("decomposed_steps")
            and not recovery.get("verification_feedback") and not recovery.get("recorded")
            and "Копия для сравнения:" not in recovery["pause_reason"]
            and acceptance_step(project, steps, state.get("plan_step", 0))
            and bool(diagnostic_files.untracked(workspace, [name], diagnostic_files.candidates(project)))
            and has_inputs(workspace, steps, diagnostics=diagnostic_files.candidates(project)))


def resume_candidate(project):
    state = project.turn_state or {}
    recovery = state.get("recovery") or {}
    if (recovery.get("pause_code") != "failover_unavailable" or recovery.get("verification_feedback")
            or recovery.get("pivot") or recovery.get("decomposed_steps") or recovery.get("in_flight")):
        return False
    reason = (recovery.get("pause_reason") or "").partition("\n")[0]
    return ((external_block(reason) or ("Исчерпаны автопродолжения шага" in reason and not has_defect(reason)))
            and acceptance_step(project, scheduled_steps(project.plan_content or ""), state.get("plan_step", 0)))


def has_inputs(workspace, steps, *, diagnostics=()):
    _, files = workspace_snapshot(workspace, diagnostics=diagnostics)
    files = {name.casefold() for name in files}
    required = {target.replace("\\", "/").casefold() for _, target, _ in steps[:-1]
                if target != "-" and not target.endswith(("/", "\\"))}
    if any("seed.sql" in task.casefold() for _, _, task in steps):
        required.add("database/seed.sql")
    return (required <= files and "database/schema.sql" in files
            and any(name.endswith(".csproj") for name in files)
            and any(Path(name).name == "app.xaml" for name in files))


def local_report(records):
    if not records or matrix_status(records) != "passed" or len({r.get("tree_id") for r in records}) != 1:
        return None
    builds = [r for r in records if r["scope"] == "dotnet_build"]
    sql = [r for r in records if r["scope"] == "sql_review"]
    if (not builds or any(r.get("evidence") != "dotnet_release" or not r.get("release_dir")
                          or not r.get("tree_id") for r in builds)
            or len(sql) != 1 or sql[0].get("evidence") != "localdb" or not sql[0].get("tables")
            or "database/schema.sql" not in {f.casefold() for f in sql[0].get("files", [])}):
        return None
    return (f"Сделано: Loomis проверил локальную сборку Release. Проектов .NET собрано — {len(builds)}. "
            f"SQL Server LocalDB выполнил скрипты во временной базе. Таблиц {sql[0]['tables']}, "
            f"строк {sql[0]['rows']}. Сборка в {builds[0]['release_dir']}.\n"
            "Полная приёмка не подтверждена. Эта проверка не подтверждает запуск интерфейса, "
            "пользовательские сценарии, откат транзакций, конкурентные записи, снимки экрана, "
            "авторство или наличие публикации на GitHub.")
