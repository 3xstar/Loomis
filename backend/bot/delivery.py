import asyncio
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from aiogram.types import FSInputFile
from fastapi import HTTPException

from backend.bot.formatting import format_for_telegram
from backend.bot.i18n import bot_language, localize_markup, translate
from backend.bot.keyboards import REVISION_HINT, can_push, inline_menu, reply_keyboard
from backend.database.db import async_session_factory
from worker.quality_gate import ARTIFACTS
from worker.sandbox import workspace_file

logger = logging.getLogger(__name__)
TELEGRAM_ZIP_LIMIT = 50 * 1024 * 1024
RESULT_ACTIONS = ("Принять проект", "Запросить правки", "Отправить на GitHub")


class ArchiveTooLarge(ValueError):
    pass


def archive_workspace(workspace: Path, archive: Path, export_file=None) -> None:
    workspace = workspace.resolve(strict=True)

    def raise_walk_error(error):
        raise error

    with ZipFile(archive, "w", ZIP_DEFLATED) as output:
        if export_file:
            path = workspace_file(workspace, export_file)
            if (path != workspace / export_file or not path.is_file() or path.stat().st_nlink > 1
                    or any(part.casefold() in ARTIFACTS for part in Path(export_file).parts)):
                raise ValueError("Недоступен файл экспорта.")
            output.write(path, path.relative_to(workspace))
        for directory, dirs, files in (() if export_file else os.walk(workspace, onerror=raise_walk_error)):
            parent = Path(directory)
            dirs[:] = sorted(name for name in dirs if name.casefold() not in ARTIFACTS
                             and not (parent / name).is_symlink() and (parent / name).resolve() == parent / name)
            for name in sorted(files):
                path = parent / name
                if name.casefold() in ARTIFACTS or path.is_symlink() or path.resolve() != path or not path.is_file():
                    continue
                output.write(path, path.relative_to(workspace))
                if archive.stat().st_size > TELEGRAM_ZIP_LIMIT:
                    raise ArchiveTooLarge
    if archive.stat().st_size > TELEGRAM_ZIP_LIMIT:
        raise ArchiveTooLarge


async def send_result_report(bot, project, owner, chat_id):
    state = project.turn_state or {}
    files = [path for path in state.get("result_files", [])
             if all(part.casefold() not in ARTIFACTS for part in Path(path).parts)]
    lines = [translate("Результат проекта {}", owner.language).format(project.name[:250])]
    status = {
        "passed": "Автопроверка пройдена.",
        "failed": "Автопроверка выявила ошибки.",
    }.get(state.get("verification_status"), "Автопроверка не запускалась.")
    lines.append(translate(status, owner.language))
    if files:
        lines.append(translate("Созданные и изменённые файлы", owner.language))
        lines.extend(f"- {' '.join(path.splitlines())[:180]}" for path in files[:12])
        if len(files) > 12:
            lines.append(translate("Ещё файлов {}", owner.language).format(len(files) - 12))
    else:
        lines.append(translate("Нет созданных или изменённых файлов.", owner.language))
    if url := state.get("result_github_url"):
        lines.append(url)
    actions = [RESULT_ACTIONS[1]]
    if project.status == "review_pending":
        actions.insert(0, RESULT_ACTIONS[0])
    if can_push(project):
        actions.append(RESULT_ACTIONS[2])
    markup = reply_keyboard([
        [f"{translate(label, owner.language)} [{project.id}]" for label in actions],
        [translate("Все проекты", owner.language)],
    ])
    locale = bot_language.set(owner.language or "ru")
    try:
        for part in format_for_telegram("\n".join(lines), project.verbosity_level or "concise",
                                        language=owner.language):
            await bot.send_message(chat_id, part, reply_markup=markup, parse_mode="HTML")
    finally:
        bot_language.reset(locale)


async def send_mobile_result(bot, project, owner, chat_id) -> None:
    try:
        with TemporaryDirectory(prefix="loomis-export-") as folder:
            archive = Path(folder) / f"Loomis-{project.id}.zip"
            # Let the writer close the ZIP before removing the temporary directory on cancellation.
            export = (project.turn_state or {}).get("export_file")
            writer = asyncio.create_task(asyncio.to_thread(
                archive_workspace, Path(project.workspace_path), archive, export,
            ))
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                await asyncio.gather(writer, return_exceptions=True)
                raise
            await bot.send_document(chat_id, FSInputFile(archive),
                                    caption=translate("Архив проекта", owner.language),
                                    parse_mode=None)
    except ArchiveTooLarge:
        await bot.send_message(
            chat_id, translate("Архив проекта превышает лимит Telegram в 50 МБ.", owner.language),
        )
    except Exception:
        logger.exception("Could not deliver mobile result for project %s", project.id)
        markup = inline_menu([[("Отправить архив", f"mobile_result:{project.id}")]])
        await bot.send_message(
            chat_id, translate("Не удалось отправить архив проекта.", owner.language),
            reply_markup=localize_markup(markup, owner.language),
        )


async def completion_summary(project):
    from backend.api.projects import project_commits, project_stats

    async with async_session_factory() as session:
        stats = await project_stats(project, session)
    try:
        commits = str(len(await project_commits(project)))
    except HTTPException:
        commits = "—"
    duration = round(stats["duration_seconds"])
    hours, remainder = divmod(duration, 3600)
    minutes, seconds = divmod(remainder, 60)
    local_url = (project.turn_state or {}).get("result_local_url")
    return (
        f"Проект завершён: {project.name}\n"
        f"Время работы: {hours:02}:{minutes:02}:{seconds:02}\n"
        f"Токены: {stats['total_tokens']}\n"
        f"Коммиты: {commits}"
        + (f"\n{local_url}" if local_url else "")
        + f"\n\n{REVISION_HINT}"
    )
