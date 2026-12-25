r"""Agent progress tracking and display module.

This module provides real-time progress tracking and formatted display
for agent execution, supporting multiple display formats and verbosity levels.

The tracker supports two display modes:
- Terminal mode: Uses a background thread for smooth 20 FPS spinner animation
- Notebook mode: Updates synchronously on each poll to avoid race conditions
  that can cause out-of-order output in Jupyter/Colab environments

Both modes use carriage return (\r) for in-place line updates.
"""

import json
import logging
import os
import re
import sys
import time
import threading
from enum import Enum
from typing import Any, Dict, List, Optional, Callable, Tuple
from typing_extensions import Literal

from ._backoff import next_wait, sleep_with_jitter

logger = logging.getLogger(__name__)


# Internal flag to use legacy time format (MM:SS.cc always)
# Set to True to revert to the old behavior where centiseconds are always shown
_USE_LEGACY_TIME_FORMAT = False

# Opt-in: run the animated repaint thread even when stdout is not a terminal
# (a terminal wrapper with no PTY, say). Any other value, ``false`` and ``0``
# included, expresses no opinion and leaves the auto-detection in charge. The
# instance-scoped ``force_display`` argument is preferred; this exists because
# run kwargs are the only lever a caller of ``agent.run(progress_format=...)``
# has.
_FORCE_DISPLAY_ENV = "AIXPLAIN_PROGRESS_FORCE_DISPLAY"
_TRUTHY = {"1", "true", "yes", "on"}


def _stdout_is_tty() -> bool:
    """Return True when stdout is an interactive terminal.

    The spinner animation is a human affordance: repainting it 20 times a
    second into a pipe produces nothing but carriage-return-terminated log
    garbage (BUG-943). Never raises -- a closed, detached or replaced
    ``sys.stdout`` (pytest capture, a ``StringIO``, a daemonized process)
    answers False.
    """
    stream = sys.stdout
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError):
        return False


# C0 controls except newline and tab, DEL, and C1 controls. Step text comes from
# the backend and its tools; printed raw, an escape sequence in it could rewrite
# the terminal (erase lines, set the clipboard through OSC 52, retitle the window).
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean(text: str) -> str:
    r"""Replace terminal control characters in *text* with a visible ``\xNN`` escape."""
    return _CONTROL_CHARS.sub(lambda match: f"\\x{ord(match.group()):02x}", text)


def _step_error_text(step: Dict) -> Optional[str]:
    """Render a step's ``error`` (``{code, message}`` or a legacy string) as display text."""
    error = step.get("error") or step.get("error_message")
    if isinstance(error, dict):
        code, message = error.get("code"), error.get("message")
        return ": ".join(str(part) for part in (code, message) if part) or None
    return str(error) if error else None


def _is_notebook_environment() -> bool:
    """Detect if running in a Jupyter/IPython notebook environment.

    Checks for IPython kernel (Jupyter) or Google Colab environment.
    This is used to determine whether to use background threading for
    spinner animation (which can cause race conditions in notebooks).

    Returns:
        True if running in a notebook environment, False otherwise.
    """
    try:
        from IPython import get_ipython

        ipython = get_ipython()
        if ipython is None:
            return False
        # ZMQInteractiveShell indicates Jupyter notebook kernel
        # TerminalInteractiveShell indicates IPython terminal (not notebook)
        shell_class = ipython.__class__.__name__
        if "ZMQ" in shell_class or "Kernel" in shell_class:
            return True
        # Check for Google Colab
        if "google.colab" in sys.modules:
            return True
        return False
    except (ImportError, AttributeError):
        return False


_DONE_STATUSES = ("completed", "failed")


def _step_status(step: Dict) -> str:
    return str(step.get("status") or "").lower()


def _is_done(step: Dict) -> bool:
    """Whether a step finished: it has output or an error, or the engine marked it done.

    A model step that only issues tool calls has no output; its ``status`` is
    the only sign it finished. A failed step carries its error in ``error`` with
    no output.
    """
    return bool(step.get("output") or _step_error_text(step)) or _step_status(step) in _DONE_STATUSES


def _has_error(step: Dict) -> bool:
    return bool(step.get("error") or step.get("error_message")) or _step_status(step) == "failed"


def _nested_steps(step: Dict) -> Optional[List[Dict]]:
    """The subagent steps of a ``delegate_task`` step, or ``None`` for any other step."""
    nested = step.get("steps")
    return nested if isinstance(nested, list) else None


def _is_delegation(step: Dict) -> bool:
    """A ``delegate_task`` step, whether or not its subagent steps have arrived yet."""
    unit = step.get("unit")
    return _nested_steps(step) is not None or (isinstance(unit, dict) and unit.get("name") == "delegate_task")


def _delegation_target(step: Dict) -> Optional[str]:
    """The subagent a ``delegate_task`` step delegated to, from its input arguments."""
    raw = step.get("input")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    target = raw.get("agent_name") if isinstance(raw, dict) else None
    return str(target) if target else None


class ProgressFormat(str, Enum):
    """Display format for agent progress."""

    STATUS = "status"  # Single updating line
    LOGS = "logs"  # Event timeline with details
    NONE = "none"  # No progress display


#: The string form of :class:`ProgressFormat`, accepted anywhere the enum is.
#: Defined in ``agent.py`` (which this module cannot import from at class-body
#: time) and re-exported here, so there is one definition rather than two that
#: can drift.
from .agent import ProgressFormatValue  # noqa: E402


class AgentProgressTracker:
    """Tracks and displays agent execution progress.

    This class handles real-time progress display during agent execution,
    supporting multiple display formats and verbosity levels.

    Display Modes:
        - Terminal: Background thread updates spinner at 20 FPS for smooth animation
        - Notebook: Synchronous updates on each poll (no background thread) to avoid
          race conditions that cause out-of-order output in Jupyter/Colab

    Attributes:
        poll_func: Callable that polls for agent status
        poll_interval: Starting time between polls in seconds (backed off by
            ``stream_progress``)
        max_polls: Maximum number of polls (None for unlimited)
        format: Display format (status, logs, none)
        verbosity: Detail level (1=minimal, 2=thoughts, 3=full I/O)
        truncate: Whether to truncate long text
    """

    SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    DISPLAY_REFRESH_RATE = 0.05  # 50ms = 20 FPS

    # Starting interval for ``stream_progress``. It used to be 0.05s, i.e. 20
    # requests/second per job with no ceiling -- 12,000 requests for a single
    # 10-minute run (BUG-942). 0.5s matches ``sync_poll``'s default and is
    # backed off from there. Note this is unrelated to DISPLAY_REFRESH_RATE,
    # which drives the local spinner and issues no requests.
    DEFAULT_POLL_INTERVAL = 0.5

    # Wall-clock budget for a ``stream_progress`` call, matching ``sync_poll``.
    DEFAULT_STREAM_TIMEOUT = 300.0

    # Upper bound on how long teardown waits for the display thread. With
    # ``Event.wait`` the loop exits in microseconds; the bound only exists so a
    # wedged render can never block the caller's run from returning.
    DISPLAY_JOIN_TIMEOUT = 1.0

    # Named so a survivor is identifiable in a thread dump instead of being one
    # more anonymous ``Thread-N``.
    DISPLAY_THREAD_NAME = "aixplain-progress-display"

    def __init__(
        self,
        poll_func: Callable[[str], Any],
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        max_polls: Optional[int] = None,
        force_display: Optional[bool] = None,
    ):
        """Initialize the progress tracker.

        Args:
            poll_func: Function that takes a URL and returns poll response
            poll_interval: Starting time in seconds between polls in
                :meth:`stream_progress`, which backs it off from there
                (default: 0.5). Unused by the start/update/finish flow, where
                the caller's own poll loop owns the interval.
            max_polls: Maximum number of polls before stopping (default: None)
            force_display: Override the terminal auto-detection for the
                animated repaint thread. ``None`` (default) animates only when
                stdout is a TTY or we are in a notebook; ``True`` always
                animates, ``False`` never does. The caller-thread output --
                the ``logs`` step timeline and the completion summary -- is
                written regardless, so a piped or captured run still gets a
                full, newline-terminated record.
        """
        self.poll = poll_func
        self.poll_interval = poll_interval
        self.max_polls = max_polls

        # Detect notebook environment once at init time
        self._is_notebook = _is_notebook_environment()

        # Gate for the background repaint thread only. Re-resolved in
        # ``start()`` because ``sys.stdout`` can be swapped between construction
        # and the run (``redirect_stdout``, notebooks, tests).
        self._force_display = force_display
        self._animate = self._resolve_animate()

        # Tracking state
        self._seen_steps: Dict[str, Dict] = {}
        self._first_seen: Dict[str, float] = {}
        self._poll_count = 0
        self._total_start_time: Optional[float] = None
        self._total_credits = 0.0
        self._total_api_calls = 0

        # Display state
        self._printed_events: Dict[str, Dict] = {}
        self._printed_thoughts: Dict[str, str] = {}  # step number ("3", "2.1") -> thought
        self._status_lines_count = 0
        self._spinner_line_len = 0  # logs mode: width of the open spinner line, to blank it
        self._spinner_frames: Dict[str, int] = {}  # Per-step frame counter for sequential animation

        # Threading for smooth animation
        self._display_thread: Optional[threading.Thread] = None
        self._stop_display = threading.Event()
        self._display_lock = threading.Lock()
        self._current_display_data: Optional[Dict] = None

        # Display options (set during stream_progress)
        self._format = ProgressFormat.STATUS
        self._verbosity = 1
        self._truncate = True

    def _resolve_animate(self) -> bool:
        """Decide whether the 20 Hz repaint thread may run.

        Only the animation is gated: the ``logs`` timeline and the completion
        summary are newline-terminated caller-thread output and are always
        written. Precedence: explicit ``force_display`` argument, then a truthy
        ``AIXPLAIN_PROGRESS_FORCE_DISPLAY`` (an opt-in only -- ``false`` is no
        opinion), then auto-detection. Notebooks are checked before ``isatty()``
        because ipykernel's ``OutStream`` is not a terminal but is a real
        display.
        """
        if self._force_display is not None:
            return self._force_display
        if os.environ.get(_FORCE_DISPLAY_ENV, "").strip().lower() in _TRUTHY:
            return True
        if self._is_notebook:
            return True
        return _stdout_is_tty()

    def stop(self) -> None:
        """Stop the display thread and wait for it to exit.

        Idempotent, safe from any thread, and safe on a tracker that never
        started a thread. Deliberately renders nothing: stopping the thread and
        printing a completion summary used to be the same call (``finish()``),
        so skipping the summary on an errored run skipped the stop too and
        leaked a thread that printed 20 times a second forever (BUG-943).
        """
        self._stop_display.set()
        thread, self._display_thread = self._display_thread, None
        if thread is None or thread is threading.current_thread():
            return
        if thread.is_alive():
            thread.join(timeout=self.DISPLAY_JOIN_TIMEOUT)
            if thread.is_alive():
                logger.warning(
                    "Progress display thread did not exit within %ss",
                    self.DISPLAY_JOIN_TIMEOUT,
                )

    def _now(self) -> float:
        """Get current timestamp."""
        return time.time()

    def _get_spinner(self) -> str:
        """Get spinner frame based on elapsed time for smooth animation."""
        elapsed = self._now() - (self._total_start_time or self._now())
        frame_duration = 0.05  # 50ms per frame
        frame_index = int(elapsed / frame_duration) % len(self.SPINNER_FRAMES)
        return self.SPINNER_FRAMES[frame_index]

    def _get_spinner_for_step(self, step_id: str) -> str:
        """Get spinner frame for a specific step with sequential animation.

        This ensures frames advance in order on each call, regardless of timing.
        Used in notebook mode where irregular poll intervals would cause
        time-based spinners to skip frames.
        """
        if step_id not in self._spinner_frames:
            self._spinner_frames[step_id] = 0
        frame_index = self._spinner_frames[step_id]
        self._spinner_frames[step_id] = (frame_index + 1) % len(self.SPINNER_FRAMES)
        return self.SPINNER_FRAMES[frame_index]

    @staticmethod
    def _payload_steps(payload: Any) -> Optional[List[Dict]]:
        """Prefer populated data steps, falling back to live progress when data is empty."""
        if not isinstance(payload, dict):
            return None
        found = None
        for key in ("data", "progress"):
            section = payload.get(key)
            if isinstance(section, dict) and isinstance(section.get("steps"), list):
                found = section["steps"]
                if found:
                    return found
        return found

    def _parse_steps(self, response: Any) -> List[Dict]:
        """Extract and normalize steps from poll response.

        Args:
            response: Poll response object

        Returns:
            List of normalized step dictionaries
        """
        # Fast path: read the steps straight off the raw poll payload. This is
        # the same location the ``to_dict()`` lookup below checks first, but
        # without a full recursive serialization of the response on every
        # poll (BUG-949). ``_normalize_steps`` copies each step, so aliasing
        # the raw payload here is safe.
        steps = self._payload_steps(getattr(response, "_raw_data", None))
        if steps is not None:
            return self._normalize_steps(steps, parent_id=None)

        raw = {}
        if hasattr(response, "to_dict"):
            try:
                raw = response.to_dict()
            except Exception:
                pass
        if not raw and hasattr(response, "_raw_data"):
            raw = response._raw_data or {}

        steps = self._payload_steps(raw.get("_raw_data"))
        if steps is None:
            steps = self._payload_steps(raw)

        if steps is None and hasattr(response, "steps"):
            steps = response.steps

        if not steps:
            return []

        return self._normalize_steps(steps, parent_id=None)

    def _normalize_steps(self, steps: List[Any], parent_id: Optional[str]) -> List[Dict]:
        """Copy steps with a ``_progress_id`` each, recursing into delegations' subagent steps.

        A nested id is scoped by its parent's: child ids are only unique within
        one delegation, so two subagents that both report ``step-0`` must not
        share display state.
        """
        normalized = []
        for i, s in enumerate(steps):
            step = dict(s) if isinstance(s, dict) else {}
            sid = step.get("id") or step.get("step_id") or f"idx-{i}"
            step["_progress_id"] = sid if parent_id is None else f"{parent_id}/{sid}"
            nested = _nested_steps(step)
            if nested is not None:
                step["steps"] = self._normalize_steps(nested, step["_progress_id"])
            normalized.append(step)
        return normalized

    @staticmethod
    def _walk_steps(steps: List[Dict], prefix: str = "", depth: int = 0) -> List[Tuple[Optional[str], int, int, Dict]]:
        """Every step depth-first as ``(label, depth, index, step)``.

        ``label`` is the nested step number (``"2.1"``), ``None`` for a top-level step.
        """
        walked: List[Tuple[Optional[str], int, int, Dict]] = []
        for idx, step in enumerate(steps):
            label = f"{prefix}{idx + 1}" if depth else None
            walked.append((label, depth, idx, step))
            nested = _nested_steps(step)
            if nested:
                walked.extend(AgentProgressTracker._walk_steps(nested, f"{label or idx + 1}.", depth + 1))
        return walked

    def _deepest_active(self, steps: List[Dict]) -> Tuple[Optional[str], int, int, Dict]:
        """The step the live line should show, as ``(label, depth, index, step)``.

        At each level the newest step still running wins (with parallel
        delegations a later sibling may already be done), else the newest; a
        running delegation is followed into its subagent's steps.
        """
        label: Optional[str] = None
        depth = 0
        level = steps
        while True:
            running = [i for i, s in enumerate(level) if not _is_done(s)]
            index = running[-1] if running else len(level) - 1
            step = level[index]
            if depth:
                label = f"{label}.{index + 1}" if label else str(index + 1)
            nested = _nested_steps(step)
            if _is_done(step) or not nested:
                self._first_seen.setdefault(step["_progress_id"], self._now())
                return label, depth, index, step
            label = label or str(index + 1)
            depth += 1
            level = nested

    def _format_elapsed(self, seconds: Optional[float]) -> str:
        """Format elapsed time as MM:SS.cc."""
        if seconds is None:
            return "--:--.--"
        m = int(seconds // 60)
        s = int(seconds % 60)
        cs = int((seconds % 1) * 100)
        return f"{m:02d}:{s:02d}.{cs:02d}"

    def _format_elapsed_ticks(self, seconds: Optional[float], is_complete: bool = False) -> str:
        """Format elapsed time with tick precision.

        Args:
            seconds: Elapsed time in seconds
            is_complete: If True, show centiseconds precision; otherwise placeholder

        Returns:
            Formatted time string (e.g., "00:05.--" while running, "00:05.23" when complete)
        """
        if seconds is None:
            return "--:--.--"
        m = int(seconds // 60)
        s = int(seconds % 60)
        if is_complete:
            # Centiseconds precision when complete
            cs = int((seconds % 1) * 100)
            return f"{m:02d}:{s:02d}.{cs:02d}"
        else:
            # Placeholder for centiseconds while running (prevents flicker)
            return f"{m:02d}:{s:02d}.--"

    def _format_multiline(self, text: str, width: int = 70) -> str:
        """Format text with word wrapping and pipe continuation."""
        if not text:
            return ""

        text = str(text).strip()
        lines = []
        paragraphs = text.split("\n")

        for para in paragraphs:
            para = para.strip()
            if not para:
                continue

            if self._truncate:
                words = para.split()
                current_line = ""
                for word in words:
                    if not current_line:
                        current_line = word
                    elif len(current_line) + len(word) + 1 <= width:
                        current_line += " " + word
                    else:
                        lines.append(current_line)
                        current_line = word
                if current_line:
                    lines.append(current_line)
            else:
                lines.append(para)

        if not lines:
            return text

        result = "│ " + lines[0]
        for line in lines[1:]:
            result += "\n    │ " + line
        return result

    def _format_json(self, data: Any, indent: int = 2) -> str:
        """Format JSON/dict with pipe indentation."""
        try:
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except Exception:
                    return self._format_multiline(data)

            json_str = json.dumps(data, indent=indent)
            lines = json_str.split("\n")

            result = "│ " + lines[0]
            for line in lines[1:]:
                result += "\n    │ " + line
            return result
        except Exception:
            return self._format_multiline(str(data))

    def _format_mentalist_plan(self, output_data: Any) -> Optional[str]:
        """Format Mentalist task plan as a readable numbered list."""
        try:
            if isinstance(output_data, str):
                try:
                    tasks = json.loads(output_data)
                except json.JSONDecodeError:
                    # Cannot parse as JSON, return None to fall back to default formatting
                    return None
            else:
                tasks = output_data

            if not isinstance(tasks, list):
                return None

            formatted_tasks = []
            for task_str in tasks:
                if isinstance(task_str, str):
                    task = json.loads(task_str)
                else:
                    task = task_str

                step_id = task.get("step_id", "?")
                name = task.get("name", "").strip()
                description = task.get("description", "").strip()
                agent = task.get("agent", "")
                expected = task.get("expectedOutput", "").strip()
                deps = task.get("dependencies", [])

                task_lines = []
                if name and description:
                    task_lines.append(f"│ {step_id}. ➤ {name}: {description}")
                elif name:
                    task_lines.append(f"│ {step_id}. ➤ {name}")
                else:
                    task_lines.append(f"│ {step_id}. ➤ {description}")

                task_lines.append(f"│      ⧈ {agent}")

                if expected:
                    task_lines.append(f"│      Expected: {expected}")

                if deps:
                    dep_names = []
                    for dep in deps:
                        if isinstance(dep, dict):
                            dep_name = dep.get("name", "")
                            if dep_name:
                                dep_names.append(dep_name)
                    if dep_names:
                        task_lines.append(f"│      ⤷ depends on: {', '.join(dep_names)}")

                formatted_tasks.append("\n    ".join(task_lines))

            result = "\n    │\n    ".join(formatted_tasks)
            return result

        except Exception:
            return None

    def _get_label(self, step: Dict, field_type: str, step_idx: int) -> str:
        """Determine semantic label based on step context."""
        unit = step.get("unit") or {}
        unit_type = (unit.get("type") or "").lower() if isinstance(unit, dict) else ""

        agent_field = step.get("agent") or step.get("agent_name") or ""
        if isinstance(agent_field, dict):
            agent_name = agent_field.get("name", "").lower()
        else:
            agent_name = str(agent_field).lower()

        output = step.get("output", "")

        if field_type == "input":
            if step_idx == 0:
                return "Query"
            elif unit_type == "tool":
                return "Input"
            else:
                return "Context"

        elif field_type == "output":
            if "response generator" in agent_name:
                return "Output"
            elif unit_type == "tool":
                return "Result ✓"
            else:
                output_str = str(output).lower()
                if "final answer" in output_str or "final_answer" in output_str:
                    return "Final Action"
                else:
                    return "Plan"

        return "Data"

    def _format_step_line(
        self,
        step: Dict,
        step_idx: int,
        icon: str,
        step_elapsed: Optional[float] = None,
        show_timing: bool = True,
        is_complete: bool = False,
        label: Optional[str] = None,
        depth: int = 0,
    ) -> str:
        """Format the main step line with proper symbols and structure.

        Args:
            step: Step data dictionary
            step_idx: Step index (0-based)
            icon: Icon to display (spinner or completion icon)
            step_elapsed: Elapsed time for this step
            show_timing: Whether to show timing information
            is_complete: Whether step is complete (affects time_ticks precision)
            label: Step number to show for a nested step (``"2.1"``); top-level
                steps are numbered from ``step_idx``
            depth: Nesting level of the step, indented two spaces per level
        """
        agent_field = step.get("agent") or step.get("agent_name") or "Unknown"
        if isinstance(agent_field, dict):
            agent_name = agent_field.get("name") or agent_field.get("id") or str(agent_field)
            is_system_agent = agent_field.get("is_system_agent", False)
        else:
            agent_name = str(agent_field)
            is_system_agent = False

        unit = step.get("unit") or {}
        if isinstance(unit, dict):
            unit_name = unit.get("name") or unit.get("id") or step.get("action") or "Unknown"
            unit_type = (unit.get("type") or "").lower()
        else:
            unit_name = step.get("action") or str(unit)
            unit_type = ""

        target = _delegation_target(step) if _is_delegation(step) else None
        if target:
            unit_name = f"{unit_name} → {target}"

        if isinstance(unit, dict):
            function = unit.get("function")
            function_type = unit.get("function_type", unit.get("functionType"))
            if function and function != unit_name:
                unit_name = function if unit_name == "Unknown" else f"{unit_name} · {function}"
            if function_type:
                unit_name = f"{unit_name} ({function_type})"

        if unit_type == "tool":
            agent_action_part = f"{agent_name} ⚒ {unit_name}"
        else:
            if is_system_agent:
                agent_action_part = f"{agent_name} (⚙) ⧈ {unit_name}"
            else:
                agent_action_part = f"{agent_name} ⧈ {unit_name}"

        number = label if label is not None else f"{step_idx + 1:2d}"
        step_line = f"{'  ' * depth}{icon} Step {number}"

        if show_timing and step_elapsed is not None:
            if _USE_LEGACY_TIME_FORMAT:
                time_str = self._format_elapsed(step_elapsed)
            else:
                time_str = self._format_elapsed_ticks(step_elapsed, is_complete)
            step_line += f" · ⏱ {time_str}"
            api_calls = step.get("api_calls") or 0
            step_line += f" · API {api_calls:2d}"
            step_credits = step.get("used_credits") or step.get("usedCredits") or 0
            step_line += f" · ${step_credits:.6f}"
            token_text = self._format_token_usage_inline(step)
            if token_text:
                step_line += f" · {token_text}"

        step_line += f" · {agent_action_part}"
        return _clean(step_line)

    def _display_refresh_loop(self, stop_event: threading.Event) -> None:
        """Background thread that refreshes display for smooth spinner animation.

        The lock is taken only to copy the shared snapshot, never across the
        render or the wait: ``update()`` takes the same lock, so a tracker that
        sat in the no-data branch held it for the whole refresh interval and
        throttled the live run polling alongside it (BUG-943).

        Waiting on the stop event rather than sleeping means :meth:`stop`
        is observed immediately instead of up to ``DISPLAY_REFRESH_RATE`` later.
        *stop_event* is this thread's own: a thread that outlived its join
        (blocked in ``print()`` on a full pipe) must never be re-armed when the
        next ``start()`` arms a new one.
        """
        while not stop_event.is_set():
            with self._display_lock:
                data = self._current_display_data.copy() if self._current_display_data else None

            steps = data.get("steps") if data else None
            if steps:
                if self._format == ProgressFormat.STATUS:
                    self._refresh_status_display(steps)
                elif self._format == ProgressFormat.LOGS:
                    self._refresh_logs_display(steps)

            if stop_event.wait(self.DISPLAY_REFRESH_RATE):
                break

    def _refresh_status_display(self, steps: List[Dict]) -> None:
        """Refresh status mode display (single updating line)."""
        label, _depth, step_num, active = self._deepest_active(steps)
        step_elapsed = self._now() - self._first_seen.get(active.get("_progress_id"), self._now())

        is_complete = _is_done(active)
        icon = "✓" if is_complete else self._get_spinner()

        status_line = self._format_step_line(
            active,
            step_num,
            icon,
            step_elapsed,
            show_timing=True,
            is_complete=is_complete,
            label=label,
        )

        if self._verbosity >= 2:
            task = active.get("task")
            if task:
                status_line += f" · ➤ {task}"
            action = active.get("action")
            if action and action != "None":
                status_line += f" · ⚡ {action}"

        if self._verbosity >= 3:
            error = _step_error_text(active)
            if error:
                error_str = str(error).replace("\n", " ").strip()
                if len(error_str) > 50:
                    error_str = error_str[:47] + "..."
                status_line += f" · → Error: {error_str}"
            elif active.get("output"):
                output = active.get("output")
                output_str = str(output).replace("\n", " ").strip()
                if len(output_str) > 50:
                    output_str = output_str[:47] + "..."
                status_line += f" · → {output_str}"

        status_line = _clean(status_line)
        current_len = len(status_line)
        if self._status_lines_count > 0 and current_len < self._status_lines_count:
            status_line += " " * (self._status_lines_count - current_len)

        print(f"\r{status_line}", end="", flush=True)
        self._status_lines_count = current_len

    def _refresh_logs_display(self, steps: List[Dict]) -> None:
        """Refresh logs mode display (repaint the live spinner line)."""
        self._draw_live_line(steps)

    def _draw_live_line(self, steps: List[Dict]) -> None:
        """Repaint the one open line at the bottom: the step running right now.

        Logs mode keeps exactly one in-place line. Parallel delegations run
        several steps at once, and giving each its own in-place spinner made
        them overwrite each other on the same terminal line.
        """
        if not steps:
            return
        label, depth, idx, step = self._deepest_active(steps)
        if _is_done(step):
            self._end_live_line()
            return
        sid = step["_progress_id"]
        icon = self._get_spinner_for_step(sid) if self._is_notebook else self._get_spinner()
        elapsed = self._now() - self._first_seen.get(sid, self._now())
        line = self._format_step_line(
            step, idx, icon, elapsed, show_timing=True, is_complete=False, label=label, depth=depth
        )
        pad = " " * max(self._spinner_line_len - len(line), 0)
        print(f"\r{line}{pad}", end="", flush=True)
        self._spinner_line_len = len(line)

    def _end_live_line(self) -> None:
        """Blank the open spinner line so the next full line starts clean."""
        if self._spinner_line_len:
            print(f"\r{' ' * self._spinner_line_len}\r", end="", flush=True)
            self._spinner_line_len = 0

    def _print_line(self, line: str) -> None:
        """Print a finished line above the live spinner line."""
        self._end_live_line()
        print(_clean(line))

    def _print_step_details(self, step: Dict, idx: int, label: Optional[str] = None, depth: int = 0) -> None:
        """Print step details for logs mode (verbosity 2+)."""
        indent = "  " * (depth + 1)
        number = label or str(idx + 1)
        if self._verbosity >= 2:
            task = step.get("task")
            if task:
                print(_clean(f"{indent}➤ {task}"))

            action = step.get("action")
            if action and action != "None":
                print(_clean(f"{indent}⚡ {action}"))

            thought = step.get("thought") or step.get("reason") or ""
            if thought:
                duplicate_step = None
                for prev_number, prev_thought in self._printed_thoughts.items():
                    if prev_thought == thought:
                        duplicate_step = prev_number
                        break

                if duplicate_step is not None:
                    print(f"{indent}∷ [see Step {duplicate_step}]")
                else:
                    thought_formatted = self._format_multiline(thought, width=70)
                    thought_text = thought_formatted[2:] if thought_formatted.startswith("│ ") else thought_formatted
                    print(_clean(f"{indent}∷ {thought_text}"))
                    self._printed_thoughts[number] = thought

        if self._verbosity >= 3:
            if step.get("input"):
                # Only the run's own first step carries the user's query.
                input_label = self._get_label(step, "input", idx if depth == 0 else -1)
                input_data = step.get("input")
                print(f"{indent}← {input_label}")
                if isinstance(input_data, dict) or (isinstance(input_data, str) and input_data.strip().startswith("{")):
                    print(_clean(f"{indent}  {self._format_json(input_data)}"))
                else:
                    print(_clean(f"{indent}  {self._format_multiline(str(input_data))}"))
            self._print_step_output(step, idx, indent)

    def _print_step_output(self, step: Dict, idx: int, indent: str) -> None:
        """Print a step's error or output block (verbosity 3)."""
        error = _step_error_text(step)
        if error:
            print(f"{indent}→ Error ✗")
            print(_clean(f"{indent}  {self._format_multiline(str(error))}"))
        elif step.get("output"):
            output_label = self._get_label(step, "output", idx)
            output_data = step.get("output")
            print(f"{indent}→ {output_label}")

            agent_field = step.get("agent") or step.get("agent_name") or ""
            if isinstance(agent_field, dict):
                agent_name = agent_field.get("name", "").lower()
            else:
                agent_name = str(agent_field).lower()

            formatted_plan = None
            if "mentalist" in agent_name and output_label == "Plan":
                formatted_plan = self._format_mentalist_plan(output_data)

            if formatted_plan:
                print(_clean(f"{indent}  {formatted_plan}"))
            elif isinstance(output_data, dict) or (
                isinstance(output_data, str) and output_data.strip().startswith("{")
            ):
                print(_clean(f"{indent}  {self._format_json(output_data)}"))
            else:
                print(_clean(f"{indent}  {self._format_multiline(str(output_data))}"))

    def _print_token_usage(self, step: Dict) -> None:
        """Print token usage for a step if available."""
        text = self._format_token_usage_inline(step)
        if text:
            print(f"  Tokens:    {text}")

    def _format_token_usage_inline(self, step: Dict) -> str:
        """Format token usage as a compact inline string, or empty if unavailable."""
        input_tok = step.get("input_tokens")
        output_tok = step.get("output_tokens")
        total_tok = step.get("total_tokens")

        if input_tok is None and output_tok is None and total_tok is None:
            return ""

        parts = []
        if input_tok is not None:
            parts.append(f"↓{input_tok}")
        if output_tok is not None:
            parts.append(f"↑{output_tok}")
        if total_tok is not None:
            parts.append(f"({total_tok})")
        return " ".join(parts)

    def _print_completion_message(self, status: str, steps: List[Dict]) -> None:
        """Print final completion message with stats."""
        total_steps = len(steps) if steps else 0
        total_elapsed = (self._now() - self._total_start_time) if self._total_start_time else 0

        prefix = "\n" if self._format == ProgressFormat.STATUS else ""

        token_suffix = ""
        total_input = getattr(self, "_total_input_tokens", 0)
        total_output = getattr(self, "_total_output_tokens", 0)
        total_tokens = total_input + total_output
        if total_input or total_output:
            token_suffix = f" · ↓{total_input} ↑{total_output} ({total_tokens})"

        if status == "SUCCESS":
            print(
                f"{prefix}✓ Completed {total_steps} steps · "
                f"⏱ {self._format_elapsed(total_elapsed)} · "
                f"API {self._total_api_calls} · "
                f"${self._total_credits:.6f}{token_suffix}"
            )
        elif status in {"FAILED", "ABORTED", "CANCELLED", "ERROR"}:
            print(
                f"{prefix}✗ Agent failed with status: {status} · "
                f"{total_steps} steps · "
                f"⏱ {self._format_elapsed(total_elapsed)} · "
                f"API {self._total_api_calls} · "
                f"${self._total_credits:.6f}{token_suffix}"
            )
        elif status == "TIMEOUT":
            print(
                f"{prefix}⏸ Stopped: progress stream timed out · "
                f"{total_steps} steps · "
                f"⏱ {self._format_elapsed(total_elapsed)} · "
                f"API {self._total_api_calls} · "
                f"${self._total_credits:.6f}{token_suffix}"
            )
        else:
            print(
                f"{prefix}⏸ Stopped: reached max polling limit ({self.max_polls}) · "
                f"{total_steps} steps · "
                f"⏱ {self._format_elapsed(total_elapsed)} · "
                f"API {self._total_api_calls} · "
                f"${self._total_credits:.6f}{token_suffix}"
            )

    # =========================================================================
    # Hook-based API for integration with resource.sync_poll via on_poll hook
    # =========================================================================

    def start(
        self,
        format: ProgressFormat = ProgressFormat.STATUS,
        verbosity: int = 1,
        truncate: bool = True,
        force_display: Optional[bool] = None,
    ) -> None:
        """Start progress tracking (call from before_run hook).

        Args:
            format: Display format (status, logs, none)
            verbosity: Detail level (1=minimal, 2=thoughts, 3=full I/O)
            truncate: Whether to truncate long text
            force_display: Override the terminal auto-detection for the
                animated repaint thread on this run. ``None`` keeps whatever
                was passed to ``__init__``.
        """
        # Tear down any thread a previous start() left running. Without this a
        # second start() -- which ``stream_progress`` performs on every call --
        # cleared the stop event and overwrote ``_display_thread``, dropping the
        # only reference to the first thread while it kept printing: two
        # spinners interleaving on one fd, and the same lost-reference shape as
        # the original leak (BUG-943).
        self.stop()

        # Reset tracking state
        self._seen_steps = {}
        self._first_seen = {}
        self._poll_count = 0
        self._total_start_time = self._now()
        self._total_credits = 0.0
        self._total_api_calls = 0
        self._printed_events = {}
        self._printed_thoughts = {}
        self._status_lines_count = 0
        self._spinner_frames = {}

        # Store display options
        self._format = format if isinstance(format, ProgressFormat) else ProgressFormat(format)
        self._verbosity = verbosity
        self._truncate = truncate

        # Re-resolve the animation gate: stdout may have been swapped since
        # __init__ (redirect_stdout, a notebook kernel, a test harness).
        if force_display is not None:
            self._force_display = force_display
        self._animate = self._resolve_animate()

        # A fresh stop event per start(). Clearing a shared one would re-arm a
        # previous thread that outlived its join -- stuck in print() on a full
        # pipe -- and put two painters on one fd with no way to join either.
        stop_event = threading.Event()
        self._stop_display = stop_event
        self._current_display_data = None

        # Start display refresh thread for smooth spinner animation.
        # Skipped in notebook environments (it causes display issues) and off a
        # terminal, where the thread would print log garbage 20 times a second
        # for the life of the run (BUG-943).
        if self._format != ProgressFormat.NONE and self._animate and not self._is_notebook:
            self._display_thread = threading.Thread(
                target=self._display_refresh_loop,
                args=(stop_event,),
                name=self.DISPLAY_THREAD_NAME,
                daemon=True,
            )
            self._display_thread.start()

    def _update_metrics(self, steps: List[Dict]) -> None:
        """Update tracking metrics from steps data."""
        self._total_credits = 0.0
        self._total_api_calls = 0
        self._total_input_tokens = 0
        self._total_output_tokens = 0
        for idx, s in enumerate(steps):
            sid = s.get("_progress_id")
            if sid not in self._first_seen:
                self._first_seen[sid] = self._now()
            self._seen_steps[sid] = s

            credits = s.get("used_credits") or s.get("usedCredits") or 0
            if credits:
                self._total_credits += float(credits)

            api_calls = s.get("api_calls") or 0
            if api_calls:
                self._total_api_calls += int(api_calls)

            input_tokens = s.get("input_tokens")
            if input_tokens is not None:
                try:
                    self._total_input_tokens += int(input_tokens)
                except (ValueError, TypeError):
                    pass

            output_tokens = s.get("output_tokens")
            if output_tokens is not None:
                try:
                    self._total_output_tokens += int(output_tokens)
                except (ValueError, TypeError):
                    pass

    def _display_logs_format(self, steps: List[Dict]) -> None:
        """Handle display for LOGS format (event timeline).

        Finished steps print as full lines; a ``delegate_task`` step prints a
        ``▸`` header when first seen, its subagent steps indented under it,
        then its own completion line after them. The step running right now
        is the one live spinner line at the bottom.
        """
        open_delegations: List[Tuple[Optional[str], int, int, Dict]] = []
        for label, depth, idx, step in self._walk_steps(steps):
            while open_delegations and open_delegations[-1][1] >= depth:
                self._print_completion(*open_delegations.pop())
            sid = step["_progress_id"]
            self._first_seen.setdefault(sid, self._now())
            if sid not in self._printed_events:
                self._printed_events[sid] = {"done": False, "output_shown": False}
                if _is_delegation(step):
                    header = self._format_step_line(step, idx, "▸", show_timing=False, label=label, depth=depth)
                    execution_id = step.get("execution_id")
                    if self._verbosity >= 2 and execution_id:
                        header += f" · ↳ execution {execution_id}"
                    self._print_line(header)
            if _is_delegation(step):
                open_delegations.append((label, depth, idx, step))
            else:
                self._print_completion(label, depth, idx, step)
        while open_delegations:
            self._print_completion(*open_delegations.pop())
        self._draw_live_line(steps)

    def _print_completion(self, label: Optional[str], depth: int, idx: int, step: Dict) -> None:
        """Print a step's completion line once it is done (and output that arrives later)."""
        printed = self._printed_events[step["_progress_id"]]
        if not _is_done(step):
            return
        if not printed["done"]:
            elapsed = self._now() - self._first_seen.get(step["_progress_id"], self._now())
            icon = "✗" if _has_error(step) else "✓"
            self._print_line(
                self._format_step_line(
                    step, idx, icon, elapsed, show_timing=True, is_complete=True, label=label, depth=depth
                )
            )
            self._print_step_details(step, idx, label, depth)
            printed["done"] = True
            printed["output_shown"] = bool(step.get("output") or step.get("error") or step.get("error_message"))
        elif not printed["output_shown"] and step.get("output") and self._verbosity >= 3:
            # Marked done by its status before its output arrived.
            self._end_live_line()
            self._print_step_output(step, idx, "  " * (depth + 1))
            printed["output_shown"] = True

    def _display_status_format_notebook(self, steps: List[Dict]) -> None:
        """Handle display for STATUS format in notebook mode (synchronous updates)."""
        if not steps:
            return

        label, _depth, step_num, active = self._deepest_active(steps)
        sid = active.get("_progress_id")
        is_complete = _is_done(active)
        step_elapsed = self._now() - self._first_seen.get(sid, self._now())

        # Use sequential spinner to prevent frame skipping from irregular poll intervals
        icon = "✓" if is_complete else self._get_spinner_for_step(sid)
        status_line = self._format_step_line(
            active,
            step_num,
            icon,
            step_elapsed,
            show_timing=True,
            is_complete=is_complete,
            label=label,
        )

        # Pad to overwrite previous longer lines
        current_len = len(status_line)
        if self._status_lines_count > 0 and current_len < self._status_lines_count:
            status_line += " " * (self._status_lines_count - current_len)

        print(f"\r{status_line}", end="", flush=True)
        self._status_lines_count = current_len

        if sid not in self._printed_events:
            self._printed_events[sid] = {"done": False}
        if is_complete:
            self._printed_events[sid]["done"] = True

    def update(self, response: Any) -> None:
        """Update progress with poll response (call from on_poll hook).

        Args:
            response: Poll response from agent execution
        """
        if self._format == ProgressFormat.NONE:
            return

        self._poll_count += 1
        steps = self._parse_steps(response)

        if not steps:
            return

        # Update metrics
        self._update_metrics(steps)

        # Update shared display data for background thread (terminal mode)
        with self._display_lock:
            self._current_display_data = {"steps": steps}

        # Handle display based on format
        if self._format == ProgressFormat.LOGS:
            self._display_logs_format(steps)
        elif self._format == ProgressFormat.STATUS and self._is_notebook:
            self._display_status_format_notebook(steps)

    def finish(self, response: Any) -> None:
        """Finish progress tracking and print completion (call from after_run hook).

        Args:
            response: Final response from agent execution
        """
        self.stop()

        if self._format == ProgressFormat.NONE:
            return

        # Get final status and steps
        status = getattr(response, "status", None)
        status_up = (str(status) if status else "").upper()
        steps = self._parse_steps(response)

        # Print completion message
        self._print_completion_message(status_up, steps)

    def stream_progress(
        self,
        url: str,
        format: ProgressFormat = ProgressFormat.STATUS,
        verbosity: int = 1,
        truncate: bool = True,
        timeout: Optional[float] = DEFAULT_STREAM_TIMEOUT,
    ) -> Any:
        """Stream agent progress until completion (standalone polling mode).

        This method implements its own polling loop and is used for standalone
        progress streaming. For integration with existing polling (via on_poll hook),
        use the start/update/finish methods instead.

        The poll interval starts at ``self.poll_interval`` and is backed off by
        10% per poll (capped at 60s) with jitter, so a fleet of clients started
        together does not stay phase-locked (BUG-942).

        Args:
            url: Polling URL to check for updates
            format: Display format (status, logs, none)
            verbosity: Detail level (1=minimal, 2=thoughts, 3=full I/O)
            truncate: Whether to truncate long text
            timeout: Wall-clock budget in seconds (default: 300). On expiry
                ``TimeoutError`` is raised, matching ``sync_poll``: a run that
                is still IN_PROGRESS is not a result, and returning one made the
                two polling surfaces disagree about what a timeout means. Pass
                ``None`` for the previous unbounded behaviour.

        Returns:
            Final response from the agent, or the last polled response if
            ``max_polls`` was reached first.

        Raises:
            TimeoutError: If *timeout* elapses before the run reaches a terminal
                status.
        """
        terminal_success = "SUCCESS"
        terminal_failures = {"FAILED", "ABORTED", "CANCELLED", "ERROR"}

        # Initialize state using start()
        self.start(format=format, verbosity=verbosity, truncate=truncate)
        # Override _total_start_time to None - will be set on first steps
        self._total_start_time = None

        deadline = None if timeout is None else self._now() + timeout
        interval = max(self.poll_interval, self.DISPLAY_REFRESH_RATE)

        try:
            while True:
                resp = self.poll(url)
                # Unconditional, matching ``update()``: a valid non-terminal
                # response carrying no ``steps`` array must still count, or
                # ``max_polls`` is unreachable and the loop never ends (BUG-942).
                self._poll_count += 1

                status = getattr(resp, "status", None)
                status_up = (str(status) if status else "").upper()

                steps = self._parse_steps(resp)

                if steps and self._total_start_time is None:
                    self._total_start_time = self._now()

                # Update metrics and display using shared logic
                if steps:
                    self._update_metrics(steps)

                    # Update shared display data for background thread (terminal mode)
                    with self._display_lock:
                        self._current_display_data = {"steps": steps}

                    # Handle display based on format
                    if self._format == ProgressFormat.LOGS:
                        self._display_logs_format(steps)
                    elif self._format == ProgressFormat.STATUS and self._is_notebook:
                        self._display_status_format_notebook(steps)

                # Check termination conditions
                if status_up == terminal_success:
                    if self._format != ProgressFormat.NONE:
                        self._print_completion_message(status_up, steps)
                    return resp

                if status_up in terminal_failures:
                    if self._format != ProgressFormat.NONE:
                        self._print_completion_message(status_up, steps)
                    return resp

                if self.max_polls is not None and self._poll_count >= self.max_polls:
                    if self._format != ProgressFormat.NONE:
                        self._print_completion_message("MAX_POLLS", steps)
                    return resp

                remaining = None if deadline is None else deadline - self._now()
                if remaining is not None and remaining <= 0:
                    logger.warning(
                        "stream_progress timed out after %ss with status %s",
                        timeout,
                        status_up or "UNKNOWN",
                    )
                    if self._format != ProgressFormat.NONE:
                        self._print_completion_message("TIMEOUT", steps)
                    raise TimeoutError(
                        f"Operation timed out after {timeout} seconds (last status: {status_up or 'UNKNOWN'})"
                    )

                sleep_with_jitter(interval, max_sleep=remaining)
                interval = next_wait(interval)

        finally:
            self.stop()
