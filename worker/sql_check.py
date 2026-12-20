"""Verify trusted educational SQL Server projects on a disposable LocalDB instance."""
import asyncio
import base64
import json
import os
import re
from pathlib import Path
from time import monotonic
from uuid import uuid4

from worker.processes import run_process
from worker.scratch import scratch_directory
from worker.tools import resolve_tool_binary

# Static Windows PowerShell code. Project text is data for SqlClient, never a
# shell argument, SQLCMD input, or part of a privileged SQL batch.
_RUNNER = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$p = Get-Content -Raw -Encoding UTF8 -LiteralPath 'input.json' | ConvertFrom-Json
$db = $p.database
$cn = New-Object System.Data.SqlClient.SqlConnection("Server=(localdb)\" + $p.instance + ";Database=master;Integrated Security=true;Pooling=false;Connect Timeout=15;ConnectRetryCount=0")
function Invoke-Batch([string]$sql, [bool]$scalar=$false) {
    $cmd = $cn.CreateCommand()
    try {
        $cmd.CommandTimeout = 45
        $cmd.CommandText = $sql
        if ($scalar) { return $cmd.ExecuteScalar() }
        [void]$cmd.ExecuteNonQuery()
    } finally { $cmd.Dispose() }
}
$stage = 'init'
try {
    $cn.Open()
    $root = (Get-Location).Path.Replace("'", "''")
    Invoke-Batch "CREATE DATABASE [$db] ON (NAME=N'qa', FILENAME=N'$root\qa.mdf') LOG ON (NAME=N'qa_log', FILENAME=N'$root\qa.ldf')"
    $cn.ChangeDatabase($db)
    Invoke-Batch "CREATE USER LoomisCheck WITHOUT LOGIN WITH DEFAULT_SCHEMA=dbo;
        ALTER ROLE db_datareader ADD MEMBER LoomisCheck;
        ALTER ROLE db_datawriter ADD MEMBER LoomisCheck;
        GRANT CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION, CREATE TYPE, CREATE SCHEMA, EXECUTE, VIEW DEFINITION TO LoomisCheck;
        GRANT ALTER, REFERENCES ON SCHEMA::dbo TO LoomisCheck;"
    Invoke-Batch "EXECUTE AS USER = 'LoomisCheck' WITH NO REVERT;"
    $check = "IF USER_NAME() <> N'LoomisCheck' OR DB_NAME() <> N'$db' THROW 51000, 'context', 1;"
    Invoke-Batch $check
    $rows = "SELECT COALESCE(SUM(p.rows),0) FROM sys.partitions p JOIN sys.tables t ON t.object_id=p.object_id WHERE t.is_ms_shipped=0 AND p.index_id IN (0,1)"
    foreach ($file in $p.scripts) {
        $stage = $file.index
        $line = 1
        if ($file.seed) { $before = Invoke-Batch $rows $true }
        foreach ($batch in $file.batches) {
            $line = $batch.line
            Invoke-Batch $batch.sql
        }
        Invoke-Batch $check
        if ($file.seed -and (Invoke-Batch $rows $true) -le $before) { throw 'empty_seed' }
    }
    if ((Invoke-Batch 'SELECT @@TRANCOUNT' $true) -ne 0) { throw 'transaction' }
    $tables = Invoke-Batch 'SELECT COUNT(*) FROM sys.tables WHERE is_ms_shipped=0' $true
    if ($tables -lt 1) { throw 'empty_schema' }
    if ((Invoke-Batch 'SELECT COUNT(*) FROM (SELECT is_disabled,is_not_trusted FROM sys.foreign_keys UNION ALL SELECT is_disabled,is_not_trusted FROM sys.check_constraints) c WHERE is_disabled=1 OR is_not_trusted=1' $true) -ne 0) { throw 'constraints' }
    $count = Invoke-Batch $rows $true
    Write-Output "OK $tables $count"
} catch {
    $e = $_.Exception.GetBaseException()
    if ($stage -eq 'init') { Write-Output "INIT $($e.Number)"; exit 2 }
    if ($e -is [System.Data.SqlClient.SqlException]) {
        $line += [Math]::Max(0, $e.LineNumber - 1)
        Write-Output "SQL $stage $line $($e.Number)"
    } elseif ($e.Message -in 'empty_seed','empty_schema','transaction','constraints') {
        Write-Output "SQL $stage $line $($e.Message)"
    } else { exit 2 }
    exit 1
} finally { $cn.Dispose() }
"""

_HINTS = {
    "empty_schema": "не создано ни одной таблицы",
    "empty_seed": "заполнение не добавило строк",
    "constraints": "есть отключённые или непроверенные ограничения CHECK или FOREIGN KEY",
    "transaction": "осталась открытая транзакция",
    "102": "ошибка синтаксиса", "156": "ошибка синтаксиса",
    "207": "неизвестное имя столбца", "208": "объект не найден",
    "515": "NULL в обязательном столбце", "547": "нарушено ограничение CHECK или FOREIGN KEY",
    "2627": "повтор первичного или уникального ключа", "2601": "повтор уникального значения",
    "2714": "объект уже существует", "2628": "значение превышает длину поля",
    "229": "недостаточно прав в тестовой базе", "111": "разделите пакеты с помощью GO",
}
_NAME = r"[a-zA-Z_][a-zA-Z_0-9]{0,95}"
_DB = rf"(?:\[{_NAME}\]|{_NAME})"
_SEED = re.compile(r"(?:^|[_\-. ])(?:seed|seeddata|sample[_-]?data|demo[_-]?data)(?:$|[_\-. ])", re.I)


def _order(name):
    stem = Path(name).stem
    return (2 if _SEED.search(stem) else 0 if re.search(r"\bschema\b", stem, re.I) else 1,
            name.casefold())


def _prepare(root, files):
    scripts = []
    names = set()
    for index, name in enumerate(files):
        source = root / name
        if source.resolve() != source or not source.is_relative_to(root) or source.stat().st_size > 8 * 1024**2:
            raise OSError(f"{name}: проверьте ссылку и размер SQL (до 8 МиБ).")
        raw = source.read_bytes()
        try:
            sql = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeError:
            raise OSError(f"{name}: сохраните SQL в UTF-8.") from None
        if re.search(r"(?im)^\s*(?::|!!)|\$\(|\b(?:OPENROWSET|OPENDATASOURCE|OPENQUERY|"
                     r"BULK\s+INSERT|xp_\w+|sp_configure|REVERT|EXEC(?:UTE)?\s+AS|"
                     r"(?:ALTER|DROP|BACKUP|RESTORE)\s+DATABASE|(?:CREATE|DROP|ALTER)\s+LOGIN)\b", sql):
            raise OSError(f"{name}: команды SQLCMD, внешние операции и смена прав не поддерживаются в LocalDB.")
        # The database is pre-created. Accept simple SSMS boilerplate only.
        for match in re.finditer(rf"(?im)^\s*(?:USE|CREATE\s+DATABASE)\s+({_DB})(?=\s|;|$)", sql):
            names.add(match[1].strip("[]").casefold())
        sql = re.sub(rf"(?im)^[ \t]*CREATE[ \t]+DATABASE[ \t]+{_DB}[ \t]*;?[ \t]*(?=--|$|\r)", "SELECT 1; ", sql)
        batches = []
        start, line = 0, 1
        for end in re.finditer(r"(?im)^[ \t]*GO[ \t]*(?:--[^\n]*)?(?:\r?\n|$)|\Z", sql):
            part = sql[start:end.start()]
            if part.strip():
                batches.append(dict(line=line, sql=part))
            line += sql.count("\n", start, end.end())
            start = end.end()
        scripts.append(dict(index=index, seed=_order(name)[0] == 2, batches=batches))
    if len(names) > 1 or names & {"master", "model", "msdb", "tempdb"}:
        raise OSError("LocalDB проверяет одну учебную базу. Уберите переходы между базами.")
    return dict(database=next(iter(names), "LoomisTest"), scripts=scripts)


def _tools():
    manager = resolve_tool_binary("sqllocaldb", {}, update_path=False)
    shell = Path(os.environ.get("SystemRoot", "")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if os.name != "nt" or not manager or manager.suffix.lower() != ".exe" or not shell.is_file():
        raise OSError("Нужны SQL Server Express LocalDB (SqlLocalDB.exe в PATH) и Windows PowerShell 5.1.")
    return manager, shell


async def verify(workspace, files, timeout):
    manager, shell = await asyncio.to_thread(_tools)
    deadline = monotonic() + timeout
    instance = "LoomisQA" + uuid4().hex[:24]
    ordered = sorted(files, key=_order)
    payload = await asyncio.to_thread(_prepare, workspace.resolve(), ordered)
    encoded = base64.b64encode(_RUNNER.encode("utf-16-le")).decode("ascii")
    async with scratch_directory("loomis-sql-") as directory:
        data = Path(directory) / "input.json"
        await asyncio.to_thread(data.write_text, json.dumps(dict(instance=instance, **payload)), encoding="utf-8")

        async def run(*argv):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            return await run_process(argv, directory=directory, timeout=remaining)

        async def listed():
            code, out, _ = await run_process((manager, "info"), directory=directory, timeout=10)
            if code:
                raise OSError("Не удалось проверить список экземпляров LocalDB.")
            return instance in out.splitlines()

        async def cleanup():
            for args in (("stop", instance, "-k"), ("delete", instance)):
                await run_process((manager, *args), directory=directory, timeout=15)
            if await listed():
                raise OSError(f"Не удалось удалить временный экземпляр LocalDB {instance}.")

        if await listed():
            raise OSError("Имя временного экземпляра LocalDB занято.")
        try:
            code, _, _ = await run(manager, "create", instance, "-s")
            if code or not await listed():
                raise OSError("Не удалось запустить отдельный экземпляр SQL Server LocalDB.")
            code, out, _ = await run(shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded)
        finally:
            await asyncio.shield(cleanup())
    result = re.fullmatch(r"OK (\d+) (\d+)", out.strip())
    if code == 0 and result:
        return dict(evidence="localdb", tables=int(result[1]), rows=int(result[2]), files=ordered)
    error = re.fullmatch(r"SQL (\d+) (\d+) ([-\w]+)", out.strip())
    if code == 1 and error:
        number = error[3]
        hint = _HINTS.get(number, "проверьте пакет SQL")
        detail = f"{ordered[int(error[1])]}, строка {error[2]}, SQL Server {number}: {hint}."
        if number in {"-2", "229", "262", "916", "15247"}:
            raise OSError(detail)
        raise ValueError(detail)
    raise OSError("Не удалось создать тестовую базу. Проверьте Windows PowerShell и SQL Server LocalDB.")
