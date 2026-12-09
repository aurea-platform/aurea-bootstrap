from __future__ import annotations

import contextvars
import os
import re
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Sequence, TypeVar

from .checks import CheckResult
from .redaction import redact

try:  # rich is an optional runtime dependency with a plain-output fallback.
    from rich.console import Console, ConsoleOptions, Group, RenderResult
    from rich.live import Live
    from rich.padding import Padding
    from rich.text import Text

    RICH_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only on systems without rich
    Console = None  # type: ignore[assignment]
    ConsoleOptions = None  # type: ignore[assignment]
    Group = None  # type: ignore[assignment]
    Live = None  # type: ignore[assignment]
    Padding = None  # type: ignore[assignment]
    RenderResult = None  # type: ignore[assignment]
    Text = None  # type: ignore[assignment]
    RICH_AVAILABLE = False


T = TypeVar("T")

AUREA_ACCENT_STYLE = "bold yellow"
DIM_STYLE = "dim"
STATUS_STYLES = {
    "OK": "green",
    "WARN": "yellow",
    "FAIL": "red",
    "INFO": "cyan",
    "RUNNING": "bold cyan",
}


SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
LIVE_REFRESH_INTERVAL_SECONDS = 0.1
TERMINAL_PROGRESS_ENV = "AUREA_TERMINAL_PROGRESS"
TERMINAL_PROGRESS_MIN_INTERVAL_SECONDS = 0.5


@dataclass(frozen=True)
class StepPhase:
    after_seconds: float
    message: str


class StepReporter:
    def __init__(self, progress: "InstallProgress") -> None:
        self._progress = progress

    def message(self, text: str) -> None:
        self._progress.step_message(text)


_CURRENT_STEP_REPORTER: contextvars.ContextVar[StepReporter | None] = contextvars.ContextVar(
    "aurea_current_step_reporter", default=None
)


def report_step_message(text: str) -> None:
    reporter = _CURRENT_STEP_REPORTER.get()
    if reporter is not None:
        reporter.message(text)


@contextmanager
def step_reporting(reporter: StepReporter) -> Iterator[None]:
    token = _CURRENT_STEP_REPORTER.set(reporter)
    try:
        yield
    finally:
        _CURRENT_STEP_REPORTER.reset(token)


@dataclass(frozen=True)
class StepExecution:
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    warnings: list[str] = field(default_factory=list)
    error_message: str = ""

    @property
    def status(self) -> str:
        if self.exit_code != 0:
            return "FAIL"
        return "WARN" if self.warnings else "OK"


@dataclass
class _InstallStepState:
    index: int
    total: int
    label: str
    running_label: str
    phases: Sequence[StepPhase] = ()
    status: str = "PENDING"
    started_at: float | None = None
    duration_seconds: float | None = None
    message: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def elapsed_seconds(self) -> float:
        if self.duration_seconds is not None:
            return self.duration_seconds
        if self.started_at is None:
            return 0.0
        return time.monotonic() - self.started_at

    @property
    def current_message(self) -> str:
        if self.message:
            return self.message
        message = self.running_label
        elapsed = self.elapsed_seconds
        for phase in sorted(self.phases, key=lambda item: item.after_seconds):
            if elapsed >= phase.after_seconds:
                message = phase.message
        return message



class CliConsole:
    def __init__(self, color: str = "auto", secrets: Sequence[str] = ()) -> None:
        self.color = "never" if os.environ.get("NO_COLOR") is not None else color
        self.secrets = secrets
        self.use_color = self._should_use_color()
        self._console = None
        if RICH_AVAILABLE:
            force_terminal = True if self.color == "always" else None
            no_color = not self.use_color
            # Bind Rich to the original stdout object. During install steps we
            # temporarily redirect sys.stdout/sys.stderr to capture subprocess
            # output; Live rendering must keep writing to the terminal, not to
            # those temporary buffers.
            self._console = Console(file=sys.stdout, force_terminal=force_terminal, no_color=no_color, highlight=False)

    def _should_use_color(self) -> bool:
        if self.color == "never":
            return False
        if self.color == "always":
            return True
        return sys.stdout.isatty()

    @property
    def rich_available(self) -> bool:
        return RICH_AVAILABLE and self._console is not None

    @property
    def interactive(self) -> bool:
        return bool(self.rich_available and (self.color == "always" or self._console.is_terminal))

    def print(self, *objects: object, **kwargs: object) -> None:
        if self.rich_available:
            self._console.print(*objects, **kwargs)
        else:
            print(*objects, **kwargs)

    def header(self, title: str, lines: Sequence[str] = ()) -> None:
        """Print a compact Aurea header shared by CLI commands."""
        if self.interactive:
            heading = Text.assemble(("◆ ", AUREA_ACCENT_STYLE), (title, "bold"))
            self._console.print(heading)
            for line in lines:
                self._console.print(f"  {line}", style=DIM_STYLE)
            self._console.print()
            return

        print(_ansi(f"◆ {title}", "bold", self.use_color))
        for line in lines:
            print(f"  {line}")
        print()

    def section(self, title: str) -> None:
        if self.interactive:
            self._console.print(Text(title, style="bold"))
            self._console.print("─" * max(4, len(title)), style=DIM_STYLE)
        else:
            print(_ansi(f"== {title} ==", "bold", self.use_color))

    def status_text(self, status: str) -> str:
        return _styled_plain_status(status, self.use_color)

    def status_field(self, status: str, width: int = 14) -> str:
        return _styled_plain_status(status, self.use_color, width=width)

    def styled_status(self, status: str) -> object:
        if not self.interactive:
            return self.status_text(status)
        return Text(_plain_status(status), style=STATUS_STYLES.get(status, "white"))

    def print_check(self, result: CheckResult, *, compact: bool = False) -> None:
        # Redact unstructured text first. Explicit database identifiers are public
        # independently of their value; do not whitelist that value in other text.
        identifiers = []
        for key in ("database", "user", "role"):
            if key in result.public_identifiers:
                value = result.public_identifiers[key]
                identifiers.append(f"{key}={value if value.isprintable() else repr(value)}")
        inline_detail = redact(result.inline_detail, self.secrets)
        # Compact presentation still preserves explicit public identifiers.
        # Redact unstructured fields before appending those identifiers.
        if compact and result.status in {"OK", "INFO"}:
            inline_detail = "; ".join(part for part in (inline_detail, ", ".join(identifiers)) if part)
            details = []
        else:
            details = [redact(detail, self.secrets) for detail in result.details] + identifiers
        result = CheckResult(result.status, redact(result.title, self.secrets), details, inline_detail)
        if self.interactive:
            title = _split_check_title(result.title)
            line = Text.assemble("  ", self.styled_status(result.status), " ", title[0])
            if result.inline_detail:
                line.append(f"  {result.inline_detail}", style=DIM_STYLE)
            self._console.print(line)
            for detail in title[1:] + display_details(result):
                self._console.print(Text(f"      {detail}"), style=DIM_STYLE if result.status in {"OK", "INFO"} else None)
            return

        title = _split_check_title(result.title)
        line = f"{self.status_field(result.status)} {title[0]}"
        if result.inline_detail:
            line = f"{line} - {result.inline_detail}"
        print(line)
        for detail in title[1:] + display_details(result):
            print(f"    {detail}")

    def print_summary(self, results: list[CheckResult]) -> None:
        counts = Counter(result.status for result in results)
        if self.interactive:
            self._console.print(Text("Summary", style="bold"))
            self._console.print(
                Text.assemble(
                    "  ", (f"{_plain_status('OK')} {counts.get('OK', 0)}", STATUS_STYLES["OK"]),
                    "   ", (f"{_plain_status('WARN')} {counts.get('WARN', 0)}", STATUS_STYLES["WARN"]),
                    "   ", (f"{_plain_status('FAIL')} {counts.get('FAIL', 0)}", STATUS_STYLES["FAIL"]),
                    "   ", (f"{_plain_status('INFO')} {counts.get('INFO', 0)}", STATUS_STYLES["INFO"]),
                )
            )
            return

        print(
            "Summary: "
            f"{counts.get('OK', 0)} OK, "
            f"{counts.get('WARN', 0)} WARN, "
            f"{counts.get('FAIL', 0)} FAIL, "
            f"{counts.get('INFO', 0)} INFO"
        )

    def print_warning(self, title: str, details: Sequence[str] = ()) -> None:
        if self.interactive:
            self._console.print(Text.assemble(self.styled_status("WARN"), " ", title))
            for detail in details:
                self._console.print(f"    {detail}", style=DIM_STYLE)
            return
        print(f"{self.status_text('WARN')} {title}")
        for detail in details:
            print(f"    {detail}")

    def print_error(self, title: str, details: Sequence[str] = ()) -> None:
        if self.interactive:
            self._console.print(Text.assemble(self.styled_status("FAIL"), " ", title))
            for detail in details:
                self._console.print(f"    {detail}")
            return
        print(f"{self.status_text('FAIL')} {title}")
        for detail in details:
            print(f"    {detail}")

    def print_success_block(self, title: str, details: Sequence[str] = ()) -> None:
        if self.interactive:
            self._console.print(Text.assemble(self.styled_status("OK"), " ", (title, "bold")))
            for detail in details:
                self._console.print(f"  {detail}")
            return
        print(f"{self.status_text('OK')} {title}")
        for detail in details:
            print(f"  {detail}")

    @contextmanager
    def running_step(self, index: int, total: int, label: str, running_label: str) -> Iterator[None]:
        # Backward-compatible one-off step renderer. The install command uses
        # InstallProgress for a full live board.
        status = _styled_status_word("RUNNING", self.use_color)
        print(f"[{index}/{total}] {label:<48} {status} - {running_label}", flush=True)
        yield

    def print_step_result(self, index: int, total: int, label: str, execution: StepExecution) -> None:
        elapsed = format_duration(execution.duration_seconds)
        status = _styled_status_word(execution.status, self.use_color, width=4)
        print(f"[{index}/{total}] {label:<48} {status} {elapsed}", flush=True)

    @contextmanager
    def install_progress(
        self,
        title: str,
        lines: Sequence[str],
        total: int,
        live: bool = True,
        activity_title: str = "Installing Aurea",
    ) -> Iterator["InstallProgress"]:
        progress = InstallProgress(self, title, lines, total, live=live, activity_title=activity_title)
        progress.start()
        try:
            yield progress
        finally:
            progress.stop()


class InstallProgress:
    def __init__(
        self,
        console: CliConsole,
        title: str,
        lines: Sequence[str],
        total: int,
        live: bool = True,
        activity_title: str = "Installing Aurea",
    ) -> None:
        self.console = console
        self.title = title
        self.lines = list(lines)
        self.total = total
        self.activity_title = activity_title
        self.steps: list[_InstallStepState] = []
        self._live = None
        self._renderable = _InstallProgressRenderable(self)
        self._plain_file = sys.stdout
        self._use_live = bool(live and console.interactive and Live is not None)
        self._last_refresh = 0.0
        self._refresh_lock = threading.Lock()
        self._refresh_stop: threading.Event | None = None
        self._refresh_thread: threading.Thread | None = None
        self._terminal_progress_enabled = self._should_emit_terminal_progress()
        self._last_terminal_progress_percent: int | None = None
        self._last_terminal_progress_emit = 0.0

    def start(self) -> None:
        if self._use_live:
            # Do not rely on Rich's auto-refresh alone. In some terminals and
            # execution paths the live render updates only when the main thread
            # calls refresh(), which makes long blocking operations such as
            # pg_dump look frozen. Aurea keeps a tiny explicit ticker that
            # refreshes the board while a step is RUNNING, so the spinner and
            # elapsed time continue to move during subprocess.wait().
            self._live = Live(self._renderable, console=self.console._console, refresh_per_second=4, transient=False, auto_refresh=False)
            self._live.start(refresh=True)
            self._last_refresh = time.monotonic()
            self._emit_terminal_progress(force=True)
            self._start_refresh_ticker()
        else:
            self.console.header(self.title, self.lines)
            print(self.activity_title)

    @property
    def is_live(self) -> bool:
        return self._live is not None

    def refresh(self, force: bool = False) -> None:
        if self._live is not None:
            now = time.monotonic()
            if not force and now - self._last_refresh < LIVE_REFRESH_INTERVAL_SECONDS:
                return
            with self._refresh_lock:
                if self._live is None:
                    return
                now = time.monotonic()
                if not force and now - self._last_refresh < LIVE_REFRESH_INTERVAL_SECONDS:
                    return
                self._live.refresh()
                self._last_refresh = now
                self._emit_terminal_progress(force=force)

    def stop(self) -> None:
        if self._live is not None:
            self._stop_refresh_ticker()
            self.refresh(force=True)
            self._live.stop()
            self._emit_terminal_progress(clear=True, force=True)
            self._live = None
        elif self.steps:
            print()

    def _start_refresh_ticker(self) -> None:
        if self._refresh_thread is not None:
            return
        stop_event = threading.Event()
        self._refresh_stop = stop_event

        def tick() -> None:
            while not stop_event.wait(LIVE_REFRESH_INTERVAL_SECONDS):
                if self._live is None:
                    return
                if any(step.status == "RUNNING" for step in self.steps):
                    try:
                        self.refresh()
                    except Exception:
                        # Rendering must never break the underlying install or
                        # backup operation. The next explicit refresh on step
                        # completion will still render the final state.
                        return

        thread = threading.Thread(target=tick, name="aurea-cli-progress-refresh", daemon=True)
        self._refresh_thread = thread
        thread.start()

    def _stop_refresh_ticker(self) -> None:
        stop_event = self._refresh_stop
        if stop_event is not None:
            stop_event.set()
        thread = self._refresh_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._refresh_stop = None
        self._refresh_thread = None

    def step_started(
        self,
        index: int,
        total: int,
        label: str,
        running_label: str,
        phases: Sequence[StepPhase] = (),
    ) -> StepReporter:
        state = _InstallStepState(
            index=index,
            total=total,
            label=label,
            running_label=running_label,
            phases=tuple(phases),
            status="RUNNING",
            started_at=time.monotonic(),
        )
        self.steps.append(state)
        if self._live is not None:
            self.refresh(force=True)
        else:
            print(f"[{index}/{total}] {label:<48} RUNNING - {state.current_message}", file=self._plain_file, flush=True)
        return StepReporter(self)

    def step_message(self, message: str) -> None:
        if not self.steps:
            return
        state = self.steps[-1]
        if state.status != "RUNNING" or state.message == message:
            return
        state.message = message
        if self._live is not None:
            self.refresh(force=True)
        else:
            print(f"    {message}", file=self._plain_file, flush=True)

    def step_finished(self, execution: StepExecution) -> None:
        if not self.steps:
            return
        state = self.steps[-1]
        state.status = execution.status
        state.duration_seconds = execution.duration_seconds
        state.warnings = execution.warnings
        if self._live is not None:
            self.refresh(force=True)
            return
        status = _styled_status_word(execution.status, self.console.use_color, width=4)
        print(
            f"[{state.index}/{state.total}] {state.label:<48} {status} {format_duration(execution.duration_seconds)}",
            file=self._plain_file,
            flush=True,
        )
        for warning in execution.warnings:
            print(f"    {warning}", file=self._plain_file)

    def _should_emit_terminal_progress(self) -> bool:
        value = os.environ.get(TERMINAL_PROGRESS_ENV, "auto").strip().lower()
        if value in {"0", "false", "no", "never", "off"}:
            return False
        return self.console.interactive

    def _emit_terminal_progress(self, *, clear: bool = False, force: bool = False) -> None:
        if not self._terminal_progress_enabled:
            return
        try:
            if clear:
                sys.__stdout__.write("\033]9;4;0\007")
                sys.__stdout__.flush()
                self._last_terminal_progress_percent = None
                self._last_terminal_progress_emit = time.monotonic()
                return
            percent = self._progress_percent()
            now = time.monotonic()
            if (
                not force
                and percent == self._last_terminal_progress_percent
                and now - self._last_terminal_progress_emit < TERMINAL_PROGRESS_MIN_INTERVAL_SECONDS
            ):
                return
            if not force and now - self._last_terminal_progress_emit < TERMINAL_PROGRESS_MIN_INTERVAL_SECONDS:
                return
            state = 2 if any(step.status == "FAIL" for step in self.steps) else 1
            sys.__stdout__.write(f"\033]9;4;{state};{percent}\007")
            sys.__stdout__.flush()
            self._last_terminal_progress_percent = percent
            self._last_terminal_progress_emit = now
        except Exception:
            self._terminal_progress_enabled = False

    def _progress_percent(self) -> int:
        if self.total <= 0:
            return 0
        completed = len([step for step in self.steps if step.status in {"OK", "WARN", "FAIL"}])
        running = len([step for step in self.steps if step.status == "RUNNING"])
        visual_completed = min(self.total, completed + (0.35 if running else 0))
        return max(0, min(100, int((visual_completed / self.total) * 100)))

    def _rich_render(self) -> object:
        if Text is None or Group is None or Padding is None:
            return ""

        rendered: list[object] = []
        rendered.append(Text.assemble(("◆ ", AUREA_ACCENT_STYLE), (self.title, "bold")))
        for line in self.lines:
            rendered.append(Text(f"  {line}", style=DIM_STYLE))
        rendered.append(Text(""))
        rendered.append(Text(self.activity_title, style="bold"))
        rendered.append(Text("─" * max(4, len(self.activity_title)), style=DIM_STYLE))
        rendered.append(self._rich_progress_line())

        if not self.steps:
            rendered.append(Text("  Waiting for the first step...", style=DIM_STYLE))
        for step in self.steps:
            rendered.append(self._rich_step_line(step))
            if step.status == "RUNNING" and step.current_message:
                rendered.append(Text(f"       {step.current_message}", style=DIM_STYLE))
            for warning in step.warnings:
                rendered.append(Text(f"       {warning}", style=STATUS_STYLES["WARN"]))

        completed = len([step for step in self.steps if step.status in {"OK", "WARN"}])
        warnings = len([step for step in self.steps if step.status == "WARN"])
        failures = len([step for step in self.steps if step.status == "FAIL"])
        if self.steps and all(step.status != "RUNNING" for step in self.steps):
            rendered.append(Text(""))
            rendered.append(
                Text.assemble(
                    "  ", (f"{completed}/{self.total} completed", "green" if failures == 0 else "white"),
                    "   ", (f"{warnings} warning(s)", STATUS_STYLES["WARN"] if warnings else DIM_STYLE),
                    "   ", (f"{failures} failure(s)", STATUS_STYLES["FAIL"] if failures else DIM_STYLE),
                )
            )

        return Padding(Group(*rendered), (0, 0, 0, 0))


    def _rich_progress_line(self) -> object:
        completed = len([step for step in self.steps if step.status in {"OK", "WARN", "FAIL"}])
        ratio = 0.0 if self.total <= 0 else self._progress_percent() / 100
        width = 28
        filled = min(width, int(width * ratio))
        if _supports_unicode():
            bar = "█" * filled + "░" * (width - filled)
        else:
            bar = "#" * filled + "-" * (width - filled)
        percent = int(ratio * 100)
        return Text.assemble(
            "  Progress ",
            (bar, "green" if completed == self.total else STATUS_STYLES["RUNNING"]),
            (f" {completed}/{self.total} {percent:>3}%", DIM_STYLE),
        )

    def _rich_step_line(self, step: _InstallStepState) -> object:
        status = step.status
        if status == "RUNNING":
            icon = spinner_frame(step.elapsed_seconds)
            style = STATUS_STYLES["RUNNING"]
            status_text = "RUNNING"
        elif status == "OK":
            icon = "✓"
            style = STATUS_STYLES["OK"]
            status_text = "OK"
        elif status == "WARN":
            icon = "!"
            style = STATUS_STYLES["WARN"]
            status_text = "WARN"
        elif status == "FAIL":
            icon = "✗"
            style = STATUS_STYLES["FAIL"]
            status_text = "FAIL"
        else:
            icon = "·"
            style = DIM_STYLE
            status_text = status

        return Text.assemble(
            "  ",
            (f"{step.index:02d} ", DIM_STYLE),
            (f"{icon} {status_text:<7}", style),
            " ",
            step.label.ljust(46),
            (format_running_duration(step.elapsed_seconds).rjust(8) if status == "RUNNING" else format_duration(step.elapsed_seconds).rjust(8), DIM_STYLE),
        )


class _InstallProgressRenderable:
    def __init__(self, progress: InstallProgress) -> None:
        self.progress = progress

    def __rich_console__(self, _console: object, _options: object) -> object:
        yield self.progress._rich_render()


def timed(action: Callable[[], T]) -> tuple[T, float]:
    started = time.monotonic()
    result = action()
    return result, time.monotonic() - started


def format_duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds // 60)
    rest = int(seconds % 60)
    return f"{minutes}m {rest:02d}s"


def format_running_duration(seconds: float) -> str:
    if seconds < 1:
        return "<1s"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    rest = int(seconds % 60)
    return f"{minutes}m {rest:02d}s"


def spinner_frame(seconds: float) -> str:
    return SPINNER_FRAMES[int(seconds * 10) % len(SPINNER_FRAMES)] if _supports_unicode() else "..."


def display_details(result: CheckResult) -> list[str]:
    return [detail for detail in result.details if detail]


def extract_warning_lines(*outputs: str) -> list[str]:
    warnings: list[str] = []
    for output in outputs:
        for line in output.splitlines():
            stripped = line.strip()
            if stripped and _looks_like_warning(stripped):
                warnings.append(stripped)
    return warnings


def redact_sensitive_output(text: str) -> str:
    return redact(text)


def plain_status(status: str, use_color: bool = False, width: int | None = None) -> str:
    return _styled_plain_status(status, use_color, width=width)


def _split_check_title(title: str) -> list[str]:
    # Keep existing check text copyable, but make Rich output a bit less cramped.
    return [title]


def _looks_like_warning(line: str) -> bool:
    return bool(re.search(r"(?i)(^|[\[\s:])warn(?:ing)?([\]\s:!.]|$)", line))


def _plain_status(status: str) -> str:
    if _supports_unicode():
        symbols = {"OK": "✓ OK", "WARN": "! WARN", "FAIL": "✗ FAIL", "INFO": "i INFO", "RUNNING": "… RUNNING"}
    else:
        symbols = {"OK": "OK", "WARN": "WARN", "FAIL": "FAIL", "INFO": "INFO", "RUNNING": "RUNNING"}
    return f"[{symbols.get(status, status)}]"


def _styled_plain_status(status: str, use_color: bool, width: int | None = None) -> str:
    text = _plain_status(status)
    if width is not None:
        text = text.ljust(width)
    return _ansi(text, _status_color(status), use_color)


def _styled_status_word(status: str, use_color: bool, width: int | None = None) -> str:
    text = status if width is None else status.ljust(width)
    return _ansi(text, _status_color(status), use_color)


def _status_color(status: str) -> str:
    return {"OK": "green", "WARN": "yellow", "FAIL": "red", "INFO": "cyan", "RUNNING": "cyan"}.get(status, "")


def _ansi(text: str, color: str, enabled: bool) -> str:
    if not enabled:
        return text
    codes = {
        "bold": "1",
        "red": "31",
        "green": "32",
        "yellow": "33",
        "blue": "34",
        "cyan": "36",
    }
    code = codes.get(color)
    return f"\033[{code}m{text}\033[0m" if code else text


def _supports_unicode() -> bool:
    encoding = (getattr(sys.stdout, "encoding", None) or getattr(sys.__stdout__, "encoding", None) or "").lower()
    return "utf" in encoding
