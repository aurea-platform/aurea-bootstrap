from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


VAR_PATTERN = re.compile(r"\$\{([^}]+)\}")
NAME_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(.*)$")


@dataclass(frozen=True)
class ComposeVariable:
    name: str
    required: bool
    expression: str
    default: str | None = None


def find_compose_variables(text: str) -> list[ComposeVariable]:
    variables: list[ComposeVariable] = []

    for match in VAR_PATTERN.finditer(text):
        expression = match.group(1)
        parsed = parse_compose_expression(expression)
        if parsed is not None:
            variables.append(parsed)

    return variables


def find_compose_variables_file(path: Path) -> list[ComposeVariable]:
    return find_compose_variables(path.read_text(encoding="utf-8"))


def parse_compose_expression(expression: str) -> ComposeVariable | None:
    match = NAME_PATTERN.match(expression)
    if not match:
        return None

    name = match.group(1)
    suffix = match.group(2)

    if suffix.startswith(":-"):
        return ComposeVariable(name=name, required=False, expression=expression, default=suffix[2:])
    if suffix.startswith("-"):
        return ComposeVariable(name=name, required=False, expression=expression, default=suffix[1:])
    if suffix.startswith(":?") or suffix.startswith("?"):
        return ComposeVariable(name=name, required=True, expression=expression)
    if suffix.startswith(":+") or suffix.startswith("+"):
        return ComposeVariable(name=name, required=False, expression=expression)
    if suffix:
        return None

    return ComposeVariable(name=name, required=True, expression=expression)


def classify_variables(variables: list[ComposeVariable]) -> tuple[list[str], list[str]]:
    required: set[str] = set()
    optional: set[str] = set()

    for variable in variables:
        if variable.required:
            required.add(variable.name)
            optional.discard(variable.name)
        elif variable.name not in required:
            optional.add(variable.name)

    return sorted(required), sorted(optional)


def validate_required_variables(required: list[str], env_values: dict[str, str]) -> list[str]:
    return [name for name in required if not env_values.get(name, "")]


def extract_host_ports(compose_text: str) -> list[int]:
    ports: set[int] = set()
    for raw_line in compose_text.splitlines():
        line = raw_line.strip().strip("'").strip('"')
        if line.startswith("-"):
            line = line[1:].strip().strip("'").strip('"')
        numeric_match = re.match(r"(?:127\.0\.0\.1:|0\.0\.0\.0:)?([0-9]{1,5}):[0-9]{1,5}(?:/(?:tcp|udp))?$", line)
        env_default_match = re.match(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-([0-9]{1,5})\}:[0-9]{1,5}(?:/(?:tcp|udp))?$", line)
        match = numeric_match or env_default_match
        if not match:
            continue
        port = int(match.group(1))
        if 0 < port <= 65535:
            ports.add(port)
    return sorted(ports)
