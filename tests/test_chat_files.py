from io import BytesIO
from uuid import UUID

from docx import Document

from backend.core import chat_files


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
