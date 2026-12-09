from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


SERVICE_NAME_PATTERN = re.compile(r"^  ([A-Za-z0-9][A-Za-z0-9_.-]*):(?:\s*(?:#.*)?)?$")
SERVICE_FIELD_PATTERN = re.compile(r"^    ([A-Za-z_][A-Za-z0-9_-]*):")


@dataclass(frozen=True)
class ComposeService:
    name: str
    has_image: bool = False
    has_build: bool = False


@dataclass(frozen=True)
class OverrideClassification:
    existing: list[str]
    custom: list[str]
    suspicious: list[str]


def find_compose_services(text: str) -> list[str]:
    return sorted(service.name for service in find_compose_service_definitions(text))


def find_compose_service_definitions(text: str) -> list[ComposeService]:
    services: dict[str, ComposeService] = {}
    in_services = False
    current_name: str | None = None
    current_has_image = False
    current_has_build = False

    def flush_current() -> None:
        nonlocal current_name, current_has_image, current_has_build
        if current_name:
            services[current_name] = ComposeService(current_name, current_has_image, current_has_build)
        current_name = None
        current_has_image = False
        current_has_build = False

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()

        if not stripped or stripped.startswith("#"):
            continue

        if not line.startswith(" ") and stripped == "services:":
            in_services = True
            continue

        if in_services and not line.startswith(" "):
            flush_current()
            break

        if not in_services:
            continue

        match = SERVICE_NAME_PATTERN.match(line)
        if match:
            flush_current()
            current_name = match.group(1)
            continue

        if current_name:
            field_match = SERVICE_FIELD_PATTERN.match(line)
            if field_match:
                field = field_match.group(1)
                if field == "image":
                    current_has_image = True
                elif field == "build":
                    current_has_build = True

    flush_current()
    return [services[name] for name in sorted(services)]


def find_compose_services_file(path: Path) -> list[str]:
    return find_compose_services(path.read_text(encoding="utf-8"))


def find_compose_service_definitions_file(path: Path) -> list[ComposeService]:
    return find_compose_service_definitions(path.read_text(encoding="utf-8"))


def find_unknown_override_services(active_services: list[str], override_services: list[str]) -> list[str]:
    active = set(active_services)
    return sorted(service for service in override_services if service not in active)


def classify_override_services(active_services: list[str], override_services: list[ComposeService]) -> OverrideClassification:
    active = set(active_services)
    existing: list[str] = []
    custom: list[str] = []
    suspicious: list[str] = []

    for service in override_services:
        if service.name in active:
            existing.append(service.name)
        elif service.has_image or service.has_build:
            custom.append(service.name)
        else:
            suspicious.append(service.name)

    return OverrideClassification(sorted(existing), sorted(custom), sorted(suspicious))
