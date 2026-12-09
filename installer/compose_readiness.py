"""Installation-only Podman readiness; never used by doctor.

Compose's Docker API waiter rejects Podman's empty health status. Keep startup
and read-only readiness separate, including dependency health gates.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path


class ReadinessError(Exception):
    pass


class ProbeTimeout(ReadinessError):
    pass


def _run(root: Path, args: list[str], timeout: float = 30):
    try:
        result = subprocess.run(["docker", *args], cwd=root, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=max(0.01, timeout))
    except subprocess.TimeoutExpired:
        raise ProbeTimeout("Container command timed out.") from None
    except OSError:
        raise ReadinessError("Container command unavailable or timed out.") from None
    return result


def is_podman(root: Path) -> bool:
    # Detect the server, not a locally installed podman executable (which could
    # address a different engine). Native emulation exposes host/store in info.
    for args in (["version", "--format", "{{json .}}"], ["info", "--format", "{{json .}}"]):
        result = _run(root, args)
        if result.returncode:
            continue
        try:
            data = json.loads(result.stdout)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if "host" in data and "store" in data:
            return True
        server = data.get("Server") or {}
        if "podman" in str(server.get("Platform", {}).get("Name", "")).lower():
            return True
        if any("podman" in str(c.get("Name", "")).lower() for c in server.get("Components", [])):
            return True
        if server.get("Platform", {}).get("Name") == "Docker Engine - Community" or any(c.get("Name") == "Engine" for c in server.get("Components", [])):
            return False
    return False


def _json(root: Path, args: list[str], remaining: float = 30):
    result = _run(root, args, min(30, remaining))
    if result.returncode:
        raise ReadinessError("Could not read container/Compose metadata; check runtime access.")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ReadinessError("Invalid container/Compose metadata.") from None


def _duration(value) -> float:
    # Container inspect durations are nanoseconds (not Compose duration strings).
    return float(value or 30_000_000_000) / 1_000_000_000


def wait_service(root: Path, name: str, model: dict, condition: str, deadline: float) -> None:
    reported = False
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        ids = _run(root, ["compose", "ps", "--all", "--quiet", name], min(30, remaining))
        if ids.returncode:
            raise ReadinessError(f"{name}: could not locate service containers.")
        containers = ids.stdout.split()
        expected = model.get("scale", model.get("deploy", {}).get("replicas", 1))
        ready = bool(containers) and len(containers) >= int(expected)
        if int(expected) == 0:
            return
        for identifier in containers:
            inspected = _json(root, ["inspect", identifier], deadline - time.monotonic())
            if not isinstance(inspected, list) or len(inspected) != 1 or not isinstance(inspected[0], dict):
                raise ReadinessError(f"{name}: invalid container inspection result.")
            data = inspected[0]
            state = data.get("State") or {}
            status = state.get("Status")
            if condition == "service_completed_successfully":
                if status in {"exited", "stopped"} and state.get("ExitCode") == 0:
                    continue
                if status in {"exited", "stopped", "dead"}:
                    raise ReadinessError(f"{name}: dependency did not complete successfully.")
                ready = False
                continue
            if status in {"exited", "stopped", "dead", "removing", "paused"}:
                raise ReadinessError(f"{name}: container is {status}.")
            if status != "running":
                ready = False
                continue
            if condition == "service_started":
                continue
            check = (data.get("Config") or {}).get("Healthcheck")
            definition = model.get("healthcheck") or {}
            required = condition == "service_healthy" or (not definition.get("disable") and definition.get("test", ["NONE"]) != ["NONE"])
            if not check or not check.get("Test") or check["Test"] == ["NONE"]:
                if required:
                    raise ReadinessError(f"{name}: required healthcheck is missing in the container; refresh target and explicitly recreate the service.")
                continue
            health = state.get("Health") or state.get("Healthcheck") or {}
            health_status = health.get("Status")
            if health_status == "healthy":
                continue
            if health_status == "unhealthy":
                raise ReadinessError(f"{name}: container is unhealthy.")
            # Podman without a working health timer may stay "starting" with
            # zero probes indefinitely. Verify the declared probe in this case
            # instead of waiting a whole additional interval at every dependency.
            if health_status == "starting" and ("Log" not in health or health["Log"] or health.get("FailingStreak") != 0):
                ready = False
                continue
            if health_status not in (None, "", "starting"):
                raise ReadinessError(f"{name}: unsupported health status.")
            test = check["Test"]
            if test[0] == "CMD":
                command = test[1:]
            elif test[0] == "CMD-SHELL":
                command = ((data.get("Config") or {}).get("Shell") or ["/bin/sh", "-c"]) + [" ".join(test[1:])]
            else:
                raise ReadinessError(f"{name}: unsupported healthcheck command.")
            if not command:
                raise ReadinessError(f"{name}: empty healthcheck command.")
            if not reported:
                print(f"{name}: runtime health unavailable; verifying configured healthcheck directly.")
                reported = True
            # Do not use `podman healthcheck run`: on-failure actions may restart
            # or stop the application. Suppress output, which can contain secrets.
            try:
                probe = _run(root, ["exec", identifier, *command], min(_duration(check.get("Timeout")), deadline - time.monotonic()))
            except ProbeTimeout:
                ready = False
                continue
            if probe.returncode in {125, 126, 127}:
                raise ReadinessError(f"{name}: healthcheck could not execute; check runtime access and tools in the image.")
            ready = ready and probe.returncode == 0
        if ready:
            print(f"{name}: readiness verified.")
            return
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise ReadinessError(f"{name}: readiness timeout; service remains unverified.")


def start_services(root: Path, selected: list[str], *, wait: bool, timeout: int, start) -> int:
    """Start only the active selection and its dependencies in graph order."""
    try:
        config = _json(root, ["compose", "config", "--format", "json"])
        models = config["services"]
        # Compose has already resolved active profiles, including whitespace and
        # the '*' wildcard. Re-filtering these models can silently omit services
        # from both startup and the final readiness check.
        names = selected or list(models)
        order, visited, visiting = [], set(), set()

        def visit(name):
            if name in visiting:
                raise ReadinessError("Cyclic Compose dependencies.")
            if name in visited:
                return
            if name not in models:
                raise ReadinessError(f"{name}: dependency missing from active Compose configuration.")
            visiting.add(name)
            for dep, rule in models[name].get("depends_on", {}).items():
                if dep not in models:
                    if not rule.get("required", True):
                        continue
                    raise ReadinessError(f"{name}: required dependency {dep} is unavailable in active profiles.")
                visit(dep)
            visiting.remove(name)
            visited.add(name)
            order.append(name)

        for name in names:
            visit(name)
        # Validate the entire graph before any application is started.
        allowed = {"service_started", "service_healthy", "service_completed_successfully"}
        for name in order:
            for rule in models[name].get("depends_on", {}).values():
                if rule.get("condition", "service_started") not in allowed:
                    raise ReadinessError(f"{name}: unsupported dependency condition.")
        deadline = time.monotonic() + timeout
        for name in order:
            for dep, rule in models[name].get("depends_on", {}).items():
                if dep not in visited:
                    continue
                try:
                    wait_service(root, dep, models[dep], rule.get("condition", "service_started"), deadline)
                except ReadinessError:
                    if rule.get("required", True):
                        raise
                    print(f"{name}: optional dependency {dep} is not ready.")
            if time.monotonic() >= deadline:
                raise ReadinessError(f"{name}: installation startup readiness timeout.")
            code = start(["up", "-d", "--no-deps", name])
            if code:
                return code
        if wait:
            completed = {dep for name in order for dep, rule in models[name].get("depends_on", {}).items()
                         if rule.get("condition") == "service_completed_successfully"}
            for name in order:
                wait_service(root, name, models[name], "service_completed_successfully" if name in completed else "running_or_healthy", deadline)
        return 0
    except (ReadinessError, KeyError, TypeError, ValueError, AttributeError) as exc:
        # Never print raw metadata, commands, or errors containing credentials.
        print("Error:", str(exc) if isinstance(exc, ReadinessError) else "Invalid Compose readiness configuration.")
        return 1
