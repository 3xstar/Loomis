"""Run Tuna and record its advertised public relay URL."""

import json
import os
import re
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path


ENDPOINT = Path("/relay_endpoint.json")
PUBLIC_URL = re.compile(r"https://[a-z0-9-]+\.[a-z0-9-]+\.(?:tuna\.am|2na\.am)/?")


def record_endpoint(url: str) -> None:
    # The endpoint is an individual bind mount, so update its contents in place.
    with ENDPOINT.open("r+", encoding="utf-8") as handle:
        document = json.loads(handle.read().lstrip("\ufeff"))
        if not isinstance(document, dict):
            raise ValueError("Invalid relay endpoint document")
        if document.get("url") == url:
            return
        document.update(url=url, updated_at=datetime.now(timezone.utc).isoformat())
        handle.seek(0)
        handle.write(json.dumps(document, indent=2) + "\n")
        handle.truncate()
    print(f"Loomis relay endpoint saved: {url}")


def main() -> int:
    if not os.environ.get("TUNA_API_KEY", "").strip():
        print("Tuna is idle. Set TUNA_TOKEN and recreate this service to start the tunnel.")
        while True:
            signal.pause()

    command = ["tuna", "http", "http://loomis-relay:8787", "--no-colors", "--inspect=false",
               "--log=stdout", "--log-format=json"]
    subdomain = os.environ.get("TUNA_SUBDOMAIN", "").strip()
    if subdomain:
        command.append(f"--subdomain={subdomain}")
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as tuna:
        signal.signal(signal.SIGTERM, lambda *_: tuna.terminate())
        for line in tuna.stdout:
            print(line, end="")
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("msg") != "Forwarding":
                continue
            url = record.get("url")
            if isinstance(url, str) and PUBLIC_URL.fullmatch(url):
                try:
                    record_endpoint(url.rstrip("/"))
                except (OSError, ValueError):
                    tuna.terminate()
                    raise
        return tuna.wait()


if __name__ == "__main__":
    raise SystemExit(main())
