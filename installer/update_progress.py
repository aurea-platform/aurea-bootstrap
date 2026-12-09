"""Plain progress for remote operators. Native command output is not a trusted log."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

from .cli_ui import step_reporting
from .docker_images import classify_docker_error, docker_failure_hint
from .env_file import parse_env_file
from .redaction import redact, secret_values


@contextmanager
def update_progress(root: Path):
    """Redact bootstrap-owned messages and use the installer's live step reporter."""
    env_file = root / ".env"
    secrets = secret_values(parse_env_file(env_file)) if env_file.is_file() else []
    secrets.extend(secret_values(os.environ))
    stream = sys.stdout

    class Progress:
        def write(self, text):
            # An invalid JDBC URL, for example, can carry credentials in the
            # username, query or fragment, not just in a password field.
            safe = re.sub(r"\b[\w+.-]+://\S+", "<url>", redact(text, secrets))
            safe = re.sub(r"(?i)\b(Bearer|Basic)\s+\S+", r"\1 <redacted>", safe)
            return stream.write(safe)

        def flush(self):
            stream.flush()

        def message(self, text):
            print(text, flush=True)

    progress = Progress()
    with redirect_stdout(progress), step_reporting(progress):
        yield


# Accept only Docker/Compose progress fields, never arbitrary daemon, registry
# or credential-helper text. In particular do not echo the tail of an error.
_STATUS = re.compile(
    r"(?:(?:Image|Container|Network|Volume) +)?"
    r"([a-zA-Z0-9][\w./:-]*(?:@sha256:[a-f0-9]{64})?) +"
    r"(Pulling|Pulled|Creating|Created|Recreating|Recreated|Starting|Started|Running|Waiting|Healthy|Unhealthy)"
    r"(?: +[\d.]+s)?", re.I)
_LAYER = re.compile(r"([0-9a-f]{12}):? +(Pull complete|Download complete|Already exists|Pulling fs layer|"
                    r"Downloading|Extracting)(?: +(?:\[[=> ]*] *)?([\d.]+[kMGT]?B(?:\s*/\s*[\d.]+[kMGT]?B)?))?", re.I)
_COPY = re.compile(r"(Copying (?:blob|config)) sha256:([a-f0-9]{64})", re.I)


def stream_docker(command: list[str], root: Path) -> int:
    cause = None
    try:
        with subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace") as process:
            for line in process.stdout:
                text = line.strip()
                if match := _STATUS.fullmatch(text) or _LAYER.fullmatch(text):
                    print(" ".join(part for part in match.groups() if part), flush=True)
                    if match.group(2).lower() == "unhealthy":
                        cause = "service healthcheck failed"
                elif match := _COPY.fullmatch(text):
                    print(f"{match[1]} {match[2][:12]}", flush=True)
                elif text.startswith("Status: Image is up to date for "):
                    print("Image is up to date.", flush=True)
                elif text.startswith("Status: Downloaded newer image for "):
                    print("Downloaded newer image.", flush=True)
                elif "unhealthy" in text.lower():
                    cause = "service healthcheck failed"
                elif "port is already allocated" in text.lower() or "address already in use" in text.lower():
                    cause = "port already in use"
                elif "exited" in text.lower():
                    cause = "service exited during startup"
                else:
                    cause = classify_docker_error(text) or cause
            code = process.wait()
    except OSError:
        print("Error: Docker CLI could not be started.", flush=True)
        return 1
    if code:
        cause = cause or f"command exited with code {code}"
        print(f"Error: {cause}. {docker_failure_hint(cause)}", flush=True)
    return code
