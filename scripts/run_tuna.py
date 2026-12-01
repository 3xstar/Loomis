"""Run Tuna and record its advertised public relay URL."""

import fcntl
import json
import os
import re
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path


ENDPOINT = Path("/relay_endpoint.json")
PUBLIC_URL = re.compile(r"https://[a-z0-9-]+\.[a-z0-9-]+\.(?:tuna\.free|tuna\.am|2na\.am)/?")
TEXT_FORWARDING = re.compile(r"\bForwarding:?\s+(\S+)", re.IGNORECASE)


def forwarding_url(line: str) -> str | None:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        match = TEXT_FORWARDING.search(line)
        url = match[1] if match else None
    else:
        if not isinstance(record, dict) or record.get("msg") != "Forwarding":
            return None
        url = record.get("url")
    if isinstance(url, str) and PUBLIC_URL.fullmatch(url):
        return url.rstrip("/")
    return None


def record_endpoint(url: str, *, fallback: bool = False) -> None:
    # The endpoint is an individual bind mount, so update its contents in place.
    with ENDPOINT.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        document = json.loads(handle.read().lstrip("\ufeff"))
        if not isinstance(document, dict):
            raise ValueError("Invalid relay endpoint document")
        previous = document.copy()
        entries = document.get("fallback_urls", [])
        entries = entries if isinstance(entries, list) else []
        if fallback:
            subdomain = url.split(".", 1)[0] + "."
            entries = [url, *(entry for entry in entries
                              if isinstance(entry, str) and not entry.startswith(subdomain))]
        else:
            document["url"] = url
        document["fallback_urls"] = list(dict.fromkeys(
            entry for entry in entries if isinstance(entry, str) and entry != document.get("url")
        ))
        if document == previous:
            return
        document["updated_at"] = datetime.now(timezone.utc).isoformat()
        handle.seek(0)
        handle.write(json.dumps(document, indent=2) + "\n")
        handle.truncate()
        handle.flush()
    print(f"Loomis relay endpoint saved: {url}")


def main() -> int:
    fallback = os.environ.get("LOOMIS_TUNA_FALLBACK") == "1"
    subdomain = os.environ.get("TUNA_SUBDOMAIN", "").strip()
    if fallback and not subdomain:
        print("European tunnel is idle. Set TUNA_EU_SUBDOMAIN to start it.")
        while True:
            signal.pause()
    if not os.environ.get("TUNA_API_KEY", "").strip():
        print("Tuna is idle. Set TUNA_TOKEN and recreate this service to start the tunnel.")
        while True:
            signal.pause()

    command = ["tuna", "http", "http://loomis-relay:8787", "--no-colors", "--inspect=false",
               "--log=stdout", "--log-format=json"]
    if subdomain:
        command.append(f"--subdomain={subdomain}")
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as tuna:
        signal.signal(signal.SIGTERM, lambda *_: tuna.terminate())
        for line in tuna.stdout:
            print(line, end="")
            url = forwarding_url(line)
            if url:
                try:
                    record_endpoint(url, fallback=fallback)
                except (OSError, ValueError):
                    tuna.terminate()
                    raise
        return tuna.wait()


if __name__ == "__main__":
    raise SystemExit(main())
