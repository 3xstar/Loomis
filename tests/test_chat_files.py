import asyncio
import json
import os
from io import BytesIO
from time import time
from types import SimpleNamespace
from uuid import UUID

import pytest
from docx import Document

from backend.core import chat_files, hub_chat
from backend.database.db import async_session_factory
from backend.database.models import User, UserModelPreset


def test_markdown_attachment_uses_native_word_formatting(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_files, "ROOT", tmp_path)
    markdown = """# **Заголовок**

## Второй
### Третий
#### Четвёртый

Обычный **жирный**, *курсив*, ***оба***, __жирный снова__, _курсив снова_,
`user_id` и CF-02A. [**Ссылка**](https://example.com/docs)

> Цитата с *выделением*.

- **Пункт**
  - *Вложенный*

3. *Номер*
4. Следующий

---

| Колонка | Значение |
| --- | ---: |
| **Ячейка** | `код` |

Непарные ** звездочки и ### решётки 😀.

```python
print(user_id)
```
"""
    message, attachments = chat_files.extract_files(
        f"<<<FILE:report.docx>>>\n{markdown}<<<END_FILE>>>", user_id=1,
    )
    assert not message
    attachment, = attachments
    _, data = chat_files.read_file(1, UUID(attachment["attachment_id"]))
    document = Document(BytesIO(data))
    paragraphs = document.paragraphs
    assert [p.style.name for p in paragraphs[:4]] == [f"Heading {n}" for n in range(1, 5)]
    assert paragraphs[0].runs[0].bold is True

    body = paragraphs[4]
    runs = {run.text: run for run in body.runs}
    assert runs["жирный"].bold is True
    assert runs["курсив"].italic is True
    assert runs["оба"].bold is True and runs["оба"].italic is True
    assert runs["жирный снова"].bold is True
    assert runs["курсив снова"].italic is True
    assert runs["user_id"].font.name == "Consolas"
    assert runs["user_id"].font.size.pt == 10
    assert "CF-02A" in body.text
    link, = body.hyperlinks
    assert link.text == "Ссылка"
    assert link.url == "https://example.com/docs"
    assert link.runs[0].bold is True

    assert paragraphs[5].style.name == "Quote"
    assert any(run.italic for run in paragraphs[5].runs)
    bullet, nested, number, next_number = paragraphs[6:10]
    assert bullet.style.name == nested.style.name == "List Bullet"
    assert bullet.runs[0].bold is True
    assert nested.runs[0].italic is True
    assert nested.paragraph_format.left_indent is not None
    assert number.style.name == next_number.style.name == "List Number"
    num_id = number._p.pPr.numPr.numId.val
    assert next_number._p.pPr.numPr.numId.val == num_id
    numbering = document.part.numbering_part.element
    assert numbering.num_having_numId(num_id).xpath("./w:lvlOverride/w:startOverride")[0].val == 3
    assert paragraphs[10]._p.xpath("./w:pPr/w:pBdr/w:bottom")

    table, = document.tables
    assert table.style.name == "Table Grid"
    assert table.cell(1, 0).paragraphs[0].runs[0].bold is True
    assert table.cell(1, 1).paragraphs[0].runs[0].font.name == "Consolas"
    assert paragraphs[-1].text == "print(user_id)"
    text = "".join(document.element.body.xpath(".//w:t/text()"))
    for artifact in ("**", "###", "```", "😀"):
        assert artifact not in text

def test_docx_source_retains_code_and_full_text(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_files, "ROOT", tmp_path)
    source = "# Report\n\n`2 ** 3`\n\n```python\n###\n2 ** 3\n```\n\n" + "x" * 250 + " tail"
    _, (attachment,) = chat_files.extract_files(
        f"<<<FILE:report.docx>>>\n{source}<<<END_FILE>>>", 1,
    )
    file_id = UUID(attachment["attachment_id"])
    _, data = chat_files.read_file(1, file_id)
    document = Document(BytesIO(data))
    assert document.paragraphs[1].text == "2 ** 3"
    assert document.paragraphs[2].text == "###\n2 ** 3"
    assert chat_files.read_source(1, file_id) == source
    with pytest.raises(FileNotFoundError):
        chat_files.read_source(2, file_id)


def test_hub_edits_one_docx_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_files, "ROOT", tmp_path / "downloads")
    source = (
        "# Отчёт\n\n"
        "## Код\n\n`2 ** 3`\n\n```python\n###\n2 ** 3\n```\n\n"
        "## Правка\n\nПервая версия.\n\n"
        "## Данные\n\n| Параметр | Значение |\n| --- | --- |\n| Код | `2 ** 3` |\n\n"
        + "Длинный абзац. " * 30 + "КОНТРОЛЬНАЯ СТРОКА\n"
    )
    other = "Чужой текст. " * 40 + "ДРУГОЙ ФАЙЛ"
    responses = iter([
        f"<<<FILE:report.docx>>>\n{source}<<<END_FILE>>>\n"
        f"<<<FILE:other.docx>>>\n{other}<<<END_FILE>>>",
        json.dumps([{"old": "Первая версия.", "new": "Вторая версия."}]),
        json.dumps([{"old": "Вторая версия.", "new": "Третья версия."}]),
        "Ответ на обычный вопрос.",
    ])
    requests = []

    async def complete_chat(messages, *, timeout):
        requests.append(messages)
        return SimpleNamespace(status="success", message=next(responses), tokens=1)

    agent = SimpleNamespace(complete_chat=complete_chat)
    monkeypatch.setattr(hub_chat, "build_agent", lambda *args, **kwargs: agent)

    async def run():
        async with async_session_factory.begin() as session:
            session.add(User(id=1, default_projects_dir=str(tmp_path)))
            session.add(UserModelPreset(id=1, name="Test", owner_id=1, adapter_type="api",
                                        config_json={"model": "fake"}))
        chat = hub_chat.HubChat(tmp_path / "hub")
        await chat.send(1, 1, "Создай два отчёта.", [], generate_files=True)
        await chat.send(1, 1, "Исправь раздел Правка в report.docx.", [], generate_files=True)
        reply = await chat.send(1, 1, "Обнови раздел Правка.", [], generate_files=True)
        await chat.send(1, 1, "Как дела?", [], generate_files=True)

        first_edit, second_edit = (json.loads(request[-1]["content"]) for request in requests[1:3])
        assert first_edit["markdown_source"] == source
        assert second_edit["markdown_source"] == source.replace("Первая версия.", "Вторая версия.")
        assert all("ДРУГОЙ ФАЙЛ" not in str(messages) for messages in requests[1:])
        assert "КОНТРОЛЬНАЯ СТРОКА" not in str(requests[-1])
        file, = reply.attachments_json
        file_id = UUID(file["attachment_id"])
        expected = source.replace("Первая версия.", "Третья версия.")
        assert chat_files.read_source(1, file_id) == expected
        _, data = chat_files.read_file(1, file_id)
        document = Document(BytesIO(data))
        assert [p.text for p in document.paragraphs] == [
            "Отчёт", "Код", "2 ** 3", "###\n2 ** 3", "Правка", "Третья версия.", "Данные",
            "Длинный абзац. " * 30 + "КОНТРОЛЬНАЯ СТРОКА",
        ]
        assert document.tables[0].cell(1, 1).text == "2 ** 3"
        assert source.index("КОНТРОЛЬНАЯ СТРОКА") > 240

        expired = time() - chat_files.TTL - 1
        os.utime(chat_files.ROOT / file_id.hex, (expired, expired))
        with pytest.raises(hub_chat.HubChatError, match="Приложите файл повторно"):
            await chat.send(1, 1, "Обнови report.docx.", [], generate_files=True)
        assert len(requests) == 4
        with pytest.raises(FileNotFoundError):
            chat_files.read_file(1, file_id)

    asyncio.run(run())


def test_docx_reports_unsupported_formatting(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_files, "ROOT", tmp_path)
    message, files = chat_files.extract_files(
        "<<<FILE:report.docx>>>\n![Картинка](https://example.com/a.png)\n\n"
        "<div>HTML</div>\n\n~~текст~~\n\n```mermaid\ngraph TD\n```\n<<<END_FILE>>>", 1,
    )
    assert len(files) == 1
    assert all(value in message for value in ("неподдерживаемое", "изображения", "HTML", "зачёркивание", "Mermaid"))


@pytest.mark.parametrize("edits", [
    [{"old": "aa", "new": "b"}],
    [{"old": "aaa", "new": "b"}, {"old": "ab", "new": "c"}],
    [{"old": "absent", "new": "b"}],
])
def test_docx_rejects_inexact_or_overlapping_edits(edits):
    with pytest.raises(ValueError):
        chat_files.apply_docx_edits("aaab", json.dumps(edits))
