"""File diagnostics shared by the orchestrator and worker."""
import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

LOG_SIZE = 2 * 1024 * 1024


def redact_diagnostic(details, secrets=()):
    credentials = (value for name, value in os.environ.items()
                   if name.upper().endswith(("API_KEY", "TOKEN", "SECRET", "PASSWORD")))
    known_secrets = {value for value in (*secrets, *credentials) if isinstance(value, str) and value}
    for secret in sorted(known_secrets, key=len, reverse=True):
        details = details.replace(secret, "[redacted]").replace(quote(secret, safe=""), "[redacted]")
    details = re.sub(r"(?i)([a-z][a-z\d+.-]*://)[^/\s@]+@", r"\1[redacted]@", details)
    details = re.sub(r"(?i)(\bbearer\s+)[^\s,;'\"]+", r"\1[redacted]", details)
    details = re.sub(
        r"""(?i)(\b(?:x[-_]api[-_]key|x-goog-api-key|api[-_ ]?key|access[-_]token|token|secret|password|key)['"]?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;&}]+)""",
        r"\1[redacted]", details,
    )
    details = re.sub(r"\b(?:sk-[\w-]{8,}|gh[pousr]_[\w-]+|github_pat_[\w-]+|AIza[\w-]{20,})\b",
                     "[redacted]", details)
    return details


class DiagnosticHandler(RotatingFileHandler):
    def shouldRollover(self, record):
        size = Path(self.baseFilename).stat().st_size if Path(self.baseFilename).is_file() else 0
        return size + len(self.format(record).encode("utf-8")) + len(os.linesep) > self.maxBytes

    def emit(self, record):
        try:
            self.emit_locked(record)
        except OSError:
            self.handleError(record)

    def emit_locked(self, record):
        # A local worker and the desktop backend can share the same log file.
        with open(self.baseFilename + ".lock", "a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                super().emit(record)
            finally:
                if self.stream is not None:
                    self.stream.close()
                    self.stream = None


def configure_diagnostics(data_dir=None):
    directory = Path(data_dir or os.environ.get("LOOMIS_DATA_DIR") or "data").resolve()
    log_path = directory / "loomis_orchestrator.log"
    logger = logging.getLogger("loomis.diagnostics")
    if any(getattr(handler, "baseFilename", None) == str(log_path) for handler in logger.handlers):
        return
    directory.mkdir(parents=True, exist_ok=True)
    handler = DiagnosticHandler(log_path, maxBytes=LOG_SIZE, backupCount=1, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(process)d] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
