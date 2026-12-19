import re
from pathlib import Path

from worker.processes import ToolBlocked
from worker.sandbox import workspace_file

from .chat_presentation import CHAT_PRESENTATION


def autonomy_instruction(mode):
    if mode == "autonomous":
        return ("Работай автономно до готового результата. Не задавай вопросов пользователю "
                "и не выводи LOOMIS_QUESTION. Самостоятельно решай неоднозначности, выполняй "
                "команды, проверяй результат и собирай требуемые итоговые файлы, включая DOCX "
                "через python-docx или pandoc, если этого требует задание.")
    if mode in {"consultative", "with_questions"}:
        return ("Используй отдельную строку LOOMIS_QUESTION: <вопрос> только на критической "
                "развилке ТЗ, где ни одно разумное допущение не позволяет продолжить.")
    return "Выполни текущий шаг целиком и передай результат для паузы между шагами."


COMPACT_PLAN = "## Компактная задача"

QUICK_CHECKS_INSTRUCTION = (
    "На промежуточных шагах используй только быстрые проверки синтаксиса и типов "
    "(например, python -m py_compile, node --check, manage.py check). "
)
FINAL_CHECKS_INSTRUCTION = (
    "На финальной приёмке один раз выполни применимые проверки: "
    "python -m py_compile, pytest, docker compose up -d --build, curl для HTTP-маршрутов и статики. "
    "Дополнительные проверки, включая Chromium и Playwright, запускай только по явному требованию ТЗ. "
)
FILE_WORK_INSTRUCTION = (
    "Объединяй Dockerfile, docker-compose.yml и .dockerignore в один шаг. "
    "Пиши сразу в целевой файл, большие файлы дополняй через edit_file или дозапись. "
    "Не инспектируй файлы срезами через python -c, используй инструменты чтения. "
)
PLAN_CHECKS_INSTRUCTION = (
    QUICK_CHECKS_INSTRUCTION + FINAL_CHECKS_INSTRUCTION + FILE_WORK_INSTRUCTION +
    "Промежуточных собраний не планируй. "
    "Не создавай в репозитории временные тестовые файлы .preview*.png, .preview.html и .utils_check.py. "
    "Не используй эмодзи. "
)


def is_compact_plan(plan):
    return COMPACT_PLAN in plan.splitlines()


def is_empty_workspace(workspace):
    return all(item.name in {".git", ".gitignore", ".loomis"} for item in workspace.iterdir())


STEP_LINE = re.compile(r"(?m)^- \[loomis\] @([^|\n]+)\|([^|\n]+)\|([^\n]+)$")


def scheduled_steps(plan):
    return [tuple(part.strip() for part in match.groups()) for match in STEP_LINE.finditer(plan)]


def approval_text(project):
    return (f"{project.plan_content}\n\nSHA-256 {project.plan_digest}"
            f"\nРевизия команды {project.agents_revision}")


def plan_team(project, configs, plan):
    roles = ", ".join(
        f"@{item.name} ({'изображения' if item.agent_role_type == 'image_gen' else 'разработка'})"
        for item in configs
    )
    steps = scheduled_steps(plan)
    review = f"отдельное, ревьюер @{steps[-1][0]}" if project.separate_review and steps else "обычное"
    commits = f", коммитов {project.target_commit_count}" if project.commit_mode == "exact_count" else ""
    return f"Команда (ревизия {project.agents_revision}, ревью {review}{commits}): {roles}"


def validate_steps(workspace, steps, roster, artists):
    paths = set()
    for executor, path, description in steps:
        if executor not in roster or not description:
            raise ValueError(f"Некорректный шаг плана для @{executor}.")
        if executor in artists:
            target = workspace_file(workspace, path)
            if target.suffix.lower() != ".png" or target in paths:
                raise ValueError(f"Для @{executor} требуется уникальный путь к PNG: {path}")
            paths.add(target)
        elif path != "-":
            workspace_file(workspace, path)


async def starting_council(workspace: Path, agents, feedback: str | None = None, *,
                           spec, previous="", publish=None, roster=None, synthesize=None, rank=None, ask=None,
                           artists=(), autonomy_mode="autonomous", target_commit_count=1):
    roster = roster or [name for name, _ in agents]
    order = "\n".join(f"{index}. {name}" for index, name in enumerate(roster, 1))
    context = f"Очередь исполнителей:\n{order}"
    if autonomy_mode == "autonomous":
        context += "\n\nДля плана разрешай неоднозначности самостоятельно. Не обращайся с вопросами к пользователю."
    if artists:
        context += "\n\nГенераторы изображений: " + ", ".join(f"@{name}" for name in artists)
        context += ("\nОни создают PNG по описанию. Если для проекта нужны иконки, логотипы или "
                    "иллюстрации, запланируй их создание до шагов, которые используют эти файлы.")
    if previous:
        context += f"\n\nПредыдущий план:\n{previous}"
    if feedback:
        context += f"\n\nПравки пользователя:\n{feedback}"

    text_agents = [(name, agent) for name, agent in agents if name not in artists]
    active = await rank(text_agents) if rank else text_agents
    if not active:
        raise ValueError("Нет доступного агента для составления плана.")
    failed = {name for name, _ in text_agents} - {name for name, _ in active}
    scope = "Сохрани не затронутые правками задачи." if previous else ""
    # An explicit multi-commit target can be met by one implementation step
    # per commit. Keep the usual planning range for the default mode.
    min_steps = target_commit_count if target_commit_count > 1 else 6
    max_steps = max(8, target_commit_count)
    step_limit = str(min_steps) if min_steps == max_steps else f"{min_steps}–{max_steps}"
    allow_compact = target_commit_count == 1 and not is_empty_workspace(workspace)
    compact_prompt = (
        f"Для одной небольшой правки одного файла можно вместо этого вернуть раздел «{COMPACT_PLAN}», "
        "строку «Критерии: <ожидаемый результат>» и ровно два текстовых шага: "
        "правка с путём к файлу и финальная приёмка с конкретной проверкой без правок файлов. "
        if allow_compact else ""
    )
    plan_prompt = (
        f"Составь план из {step_limit} логически цельных шагов. "
        f"{compact_prompt}"
        "Составь полный план и верни только Markdown. Укажи критерии проверки. "
        f"{CHAT_PRESENTATION} "
        f"Учти правки пользователя. {scope}\n"
        "Распредели цельные шаги по ролям без пересечений. "
        "Последний шаг начни словами «Финальная приёмка»: назначь исполнителя, который "
        "запустит нужные проверки, устранит найденные дефекты и подтвердит готовность. "
        "Добавь все исполняемые шаги в формате `- [loomis] @Имя | путь | описание`. "
        "Для текстового шага укажи относительный путь к одному итоговому файлу, если его можно "
        "однозначно определить из ТЗ, иначе укажи «-». Для проверки укажи «-». "
        "Для генератора укажи уникальный путь к PNG и самостоятельное визуальное описание. "
        "Используй точные имена из актуальной очереди."
    )
    step_title = "Правка плана по замечанию" if feedback else "Формирование плана"
    failures = []
    for name, lead in active:
        order = "\n".join(f"{index}. {member}" for index, member in enumerate(
            (member for member in roster if member not in failed), 1,
        ))
        plan_context = (
            f"{context}\n\nАктуальная очередь:\n{order}\n"
            f"Ведущий: @{name}."
        )
        correction = ""
        for _ in range(2):
            prompt = plan_prompt if synthesize else f"{plan_prompt}\n{PLAN_CHECKS_INSTRUCTION}"
            if correction:
                prompt += f"\n{correction}"
            plan = await (synthesize(lead, f"{prompt}\n\n{plan_context}", spec, step_title) if synthesize else
                          ask(lead, prompt, f"{spec}\n\n{plan_context}", step_title) if ask else
                          lead.ask_question(prompt, f"{spec}\n\n{plan_context}"))
            if plan.status != "success":
                break
            if autonomy_mode == "autonomous":
                plan.message = re.sub(r"(?m)^.*LOOMIS_QUESTION.*$", "", plan.message).strip()
            try:
                steps = scheduled_steps(plan.message)
                if is_compact_plan(plan.message):
                    if not allow_compact:
                        raise ValueError("Компактная задача подходит только для одной правки существующего проекта.")
                    if (len(steps) != 2 or steps[0][1] == "-" or steps[1][1] != "-"
                            or any(name in artists for name, _, _ in steps)
                            or not re.search(r"(?im)^Критерии:[ \t]*\S", plan.message)
                            or not re.match(r"Финальная при[её]мка\b[\s.:—-]+\w", steps[1][2], re.I)):
                        raise ValueError("Нужны критерии, одна правка файла и финальная приёмка с проверкой.")
                elif not min_steps <= len(steps) <= max_steps:
                    raise ValueError(f"План должен содержать {step_limit} цельных шагов.")
                validate_steps(workspace, steps, set(roster) - failed, artists)
            except (ValueError, OSError) as exc:
                correction = f"Исправь план: {exc}"
            else:
                correction = ""
                break
        if plan.status == "success" and not correction:
            break
        failed.add(name)
        failure = correction or plan.message or "Модель вернула пустой ответ."
        failures.append(f"{name}: {failure}")
    else:
        raise ValueError("\n".join(failures))
    result = f"# Очередь исполнителей\n\n{order}\n\n{plan.message}"
    if publish:
        await publish(lead, result, step_title)
    return result
