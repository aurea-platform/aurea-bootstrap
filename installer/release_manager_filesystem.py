from __future__ import annotations

import os
import shutil
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


RELEASE_MANAGER_SERVICE = "aurea-release-manager"


@dataclass(frozen=True)
class CommandResult:
    command: Sequence[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def configure_release_manager_filesystem_access(repo_root: Path) -> int:
    setfacl = shutil.which("setfacl")
    uid = None
    acl_results: list[CommandResult] = []

    if setfacl is None:
        acl_warning = "[WARN] setfacl was not found; release-manager filesystem ACLs were not configured."
    else:
        uid = read_release_manager_uid(repo_root)
        if uid is None:
            acl_warning = "[WARN] Could not read aurea-release-manager UID; filesystem ACLs were not configured."
        else:
            acl_warning = "[WARN] aurea-release-manager still cannot access bootstrap .env or .git after ACL setup."
            acl_results = [run_command_result(command, repo_root) for command in build_acl_commands(repo_root, uid, str(os.getuid()), setfacl=setfacl)]

    if verify_release_manager_filesystem_access(repo_root):
        return 0

    print(acl_warning)
    print_failed_acl_output(acl_results)
    print_manual_acl_commands(repo_root, uid or "<uid>")
    return 0


def read_release_manager_uid(repo_root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["docker", "compose", "exec", "-T", RELEASE_MANAGER_SERVICE, "id", "-u"],
            cwd=repo_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    uid = (completed.stdout or "").strip()
    if completed.returncode != 0 or not uid.isdigit():
        return None
    return uid


def build_acl_commands(repo_root: Path, rm_uid: str, host_uid: str, setfacl: str = "setfacl") -> list[list[str]]:
    access_acl = f"u:{rm_uid}:rwX,u:{host_uid}:rwX"
    default_acl = f"d:u:{rm_uid}:rwX,d:u:{host_uid}:rwX"
    return [
        [setfacl, "-R", "-m", access_acl, str(repo_root)],
        ["find", str(repo_root), "-type", "d", "-exec", setfacl, "-m", default_acl, "{}", "+"],
    ]


def verify_release_manager_filesystem_access(repo_root: Path) -> bool:
    probe_script = (
        'root="${AUREA_BOOTSTRAP_ROOT:-/opt/aurea}"\n'
        'probe="$root/.git/.aurea-release-manager-write-test"\n'
        'head -c 1 "$root/.env" >/dev/null &&\n'
        'touch "$probe"\n'
        'status=$?\n'
        'rm -f "$probe" || status=$?\n'
        'exit "$status"'
    )
    return run_command(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            RELEASE_MANAGER_SERVICE,
            "sh",
            "-c",
            probe_script,
        ],
        repo_root,
    )


def run_command(command: Sequence[str], repo_root: Path) -> bool:
    return run_command_result(command, repo_root).ok


def run_command_result(command: Sequence[str], repo_root: Path) -> CommandResult:
    try:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(command=command, returncode=124, stdout=exc.stdout or "", stderr=exc.stderr or "")
    except OSError as exc:
        return CommandResult(command=command, returncode=1, stderr=str(exc))
    return CommandResult(command=command, returncode=completed.returncode, stdout=completed.stdout or "", stderr=completed.stderr or "")


def print_failed_acl_output(results: Sequence[CommandResult]) -> None:
    failed_results = [result for result in results if not result.ok]
    if not failed_results:
        return

    print("       Failed ACL command output:")
    for result in failed_results:
        print(f"       $ {shlex.join(result.command)}")
        if result.stderr:
            print_indented_output(result.stderr)
        if result.stdout:
            print_indented_output(result.stdout)


def print_indented_output(output: str) -> None:
    for line in output.rstrip().splitlines():
        print(f"       {line}")


def print_manual_acl_commands(repo_root: Path, uid: str = "<uid>") -> None:
    quoted_root = shlex.quote(str(repo_root))
    print("       Manual fix:")
    if uid == "<uid>":
        print(f"       uid=$(cd {quoted_root} && docker compose exec -T {RELEASE_MANAGER_SERVICE} id -u)")
    else:
        print(f"       uid={uid}")
    print(f"       setfacl -R -m u:$uid:rwX {quoted_root}")
    print(f"       find {quoted_root} -type d -exec setfacl -m d:u:$uid:rwX {{}} +")
