"""Unit tests for the v2 agent progress formatter."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aixplain import Agent, ProgressFormat
from aixplain import AgentProgressTracker


def _tracker() -> AgentProgressTracker:
    """Create a tracker with a no-op poll function."""
    return AgentProgressTracker(poll_func=lambda _: None)


def test_format_token_usage_inline_uses_arrow_style():
    """Token usage should render with input/output arrows and total in parentheses."""
    tracker = _tracker()

    text = tracker._format_token_usage_inline(
        {
            "input_tokens": 510,
            "output_tokens": 536,
            "total_tokens": 1046,
        }
    )

    assert text == "↓510 ↑536 (1046)"


def test_format_step_line_includes_arrow_style_tokens():
    """Step lines should include the compact token summary in logs/status output."""
    tracker = _tracker()

    line = tracker._format_step_line(
        {
            "agent": {"name": "Responder"},
            "unit": {"name": "Final Answer", "type": "llm"},
            "api_calls": 1,
            "used_credits": 0.123456,
            "input_tokens": 510,
            "output_tokens": 536,
            "total_tokens": 1046,
        },
        step_idx=0,
        icon="✓",
        step_elapsed=1.23,
        show_timing=True,
        is_complete=True,
    )

    assert "· ↓510 ↑536 (1046) ·" in line


def test_completion_message_includes_arrow_style_totals(capsys):
    """Completion summaries should use the same token formatting."""
    tracker = _tracker()
    tracker._format = "logs"
    tracker._total_start_time = tracker._now()
    tracker._total_api_calls = 3
    tracker._total_credits = 0.654321
    tracker._total_input_tokens = 510
    tracker._total_output_tokens = 536

    tracker._print_completion_message("SUCCESS", [{}, {}])

    captured = capsys.readouterr().out
    assert "↓510 ↑536 (1046)" in captured


class TestProgressKwargsStayOffTheWire:
    """``progress_*`` configure the client-side display, never the run body.

    They were in no filter, so ``build_run_payload``'s catch-all snake_case →
    camelCase forwarder put them in the run POST — coupling the SDK's display
    options to the backend's input contract (BUG-1091). The tracker must keep
    receiving them: ``before_run`` sees the *unfiltered* kwargs.
    """

    PROGRESS_KWARGS = {"progress_format": "logs", "progress_verbosity": 2, "progress_truncate": False}

    @staticmethod
    def _runnable_agent():
        agent = Agent.from_dict({"id": "a1", "name": "t"})
        agent.context = MagicMock()
        agent.status = None
        fake_result = MagicMock()
        fake_result.url = None
        fake_result.completed = True
        agent.handle_run_response = lambda response, **kw: fake_result
        return agent

    def test_progress_kwargs_absent_from_build_run_payload(self):
        agent = self._runnable_agent()
        payload = agent.build_run_payload(query="hi", **self.PROGRESS_KWARGS)

        for key in self.PROGRESS_KWARGS:
            assert key not in payload

    def test_progress_kwargs_absent_from_the_posted_body(self):
        agent = self._runnable_agent()
        agent.run(query="hi", **self.PROGRESS_KWARGS)

        body = agent.context.client.request.call_args.kwargs["json"]
        for key in self.PROGRESS_KWARGS:
            assert key not in body
        assert body["query"] == {"input": "hi"}

    def test_tracker_still_receives_the_progress_kwargs(self):
        agent = self._runnable_agent()
        observed = {}

        def capture(kwargs):
            observed.update({k: kwargs.get(k) for k in self.PROGRESS_KWARGS})

        agent._start_progress_tracker = capture
        agent.run(query="hi", **self.PROGRESS_KWARGS)

        assert observed == self.PROGRESS_KWARGS


class TestSdkRequestKwargsStayOffTheAgentWire:
    """``api_key`` / ``resource_path`` are dispatch params, never model input."""

    @staticmethod
    def _runnable_agent():
        return TestProgressKwargsStayOffTheWire._runnable_agent()

    def test_api_key_never_reaches_the_agent_run_body(self):
        agent = self._runnable_agent()
        agent.run(query="hi", api_key="SECRET", resource_path="sdk/agents")

        body = agent.context.client.request.call_args.kwargs["json"]
        assert "api_key" not in body
        assert "resource_path" not in body
        assert "SECRET" not in str(body)


def _response(steps, status="SUCCESS"):
    """A minimal stand-in for a poll response carrying ``steps``."""
    return SimpleNamespace(steps=steps, status=status, _raw_data={})


def _step(sid="s1", **extra):
    step = {
        "id": sid,
        "agent": {"name": "Bot"},
        "unit": {"name": "Think", "type": "llm"},
        "api_calls": 1,
        "used_credits": 0.001,
    }
    step.update(extra)
    return step


class TestParseSteps:
    def test_normalizes_steps_with_progress_ids(self):
        tracker = _tracker()

        steps = tracker._parse_steps(_response([{"id": "a"}, {"step_id": "b"}, {}]))

        assert [s["_progress_id"] for s in steps] == ["a", "b", "idx-2"]

    def test_reads_steps_from_raw_data(self):
        tracker = _tracker()
        response = SimpleNamespace(_raw_data={"data": {"steps": [{"id": "nested"}]}})

        assert [s["_progress_id"] for s in tracker._parse_steps(response)] == ["nested"]

    def test_missing_steps_yields_empty_list(self):
        tracker = _tracker()

        assert tracker._parse_steps(SimpleNamespace(_raw_data={})) == []

    def test_raw_data_steps_skip_to_dict(self):
        """Each poll must not fully re-serialize the response (BUG-949)."""
        tracker = _tracker()
        to_dict = MagicMock(side_effect=AssertionError("to_dict must not be called"))
        response = SimpleNamespace(_raw_data={"data": {"steps": [{"id": "a"}]}}, to_dict=to_dict)

        steps = tracker._parse_steps(response)

        assert [s["_progress_id"] for s in steps] == ["a"]
        to_dict.assert_not_called()

    def test_raw_data_steps_are_copied_not_aliased(self):
        tracker = _tracker()
        raw_step = {"id": "a"}
        response = SimpleNamespace(_raw_data={"data": {"steps": [raw_step]}})

        steps = tracker._parse_steps(response)
        steps[0]["mutated"] = True

        assert "mutated" not in raw_step and "_progress_id" not in raw_step

    def test_falls_back_to_to_dict_without_raw_steps(self):
        tracker = _tracker()
        response = SimpleNamespace(_raw_data=None, to_dict=lambda: {"data": {"steps": [{"id": "td"}]}})

        assert [s["_progress_id"] for s in tracker._parse_steps(response)] == ["td"]


class TestLogsFormatEmitsPerStepLines:
    def test_update_prints_a_line_per_step_and_completion(self, capsys):
        tracker = _tracker()
        tracker._is_notebook = True
        tracker.start(format=ProgressFormat.LOGS, verbosity=1)

        tracker.update(_response([_step("s1")]))
        tracker.update(_response([_step("s1", output="done")]))
        tracker.finish(_response([_step("s1", output="done")]))

        out = capsys.readouterr().out
        # The spinner line also reads "Step  1" and the summary also carries a
        # "✓", so only the completed step's own line matches this.
        assert "✓ Step  1" in out
        assert "✓ Completed 1 steps" in out


class TestStatusFormat:
    def test_none_format_stays_silent(self, capsys):
        tracker = _tracker()
        tracker._is_notebook = True
        tracker.start(format=ProgressFormat.NONE)

        tracker.update(_response([_step("s1")]))
        tracker.finish(_response([_step("s1")]))

        assert capsys.readouterr().out == ""

    def test_finish_reports_failure_status(self, capsys):
        tracker = _tracker()
        tracker._is_notebook = True
        tracker.start(format=ProgressFormat.LOGS)

        tracker.finish(_response([_step("s1")], status="FAILED"))

        assert "Agent failed with status: FAILED" in capsys.readouterr().out


class TestBackendStepTextCannotDriveTheTerminal:
    """Step text from the backend and its tools is printed with control characters escaped (BUG-2555).

    An OSC 52 sequence writes the terminal's clipboard, ``ESC[2K`` erases a line
    and a bare CR rewinds it; printed raw, any of them lets a tool's output
    rewrite what the user sees.
    """

    OSC52 = "\x1b]52;c;ZWNobyBwd25lZA==\x07"
    ERASE = "\x1b[2K\rall good"
    CONTROL_BYTES = {chr(code) for code in (*range(0x00, 0x09), *range(0x0B, 0x20), *range(0x7F, 0xA0))}

    @staticmethod
    def _run(verbosity, step, fmt=ProgressFormat.LOGS, truncate=True):
        tracker = AgentProgressTracker(poll_func=lambda _: None, force_display=False)
        tracker.start(format=fmt, verbosity=verbosity, truncate=truncate)
        tracker.update(SimpleNamespace(to_dict=lambda: {"data": {"steps": [step]}}))
        tracker.stop()
        return tracker

    @staticmethod
    def _step(**fields):
        step = {
            "step_id": "s1",
            "status": "completed",
            "agent": {"name": "Researcher"},
            "unit": {"name": "Search", "type": "tool"},
        }
        step.update(fields)
        return step

    def _assert_clean(self, out):
        leaked = sorted({hex(ord(ch)) for ch in out if ch in self.CONTROL_BYTES and ch != "\r"})
        assert not leaked, f"control characters reached the terminal: {leaked}"

    @pytest.mark.parametrize("field", ["output", "thought", "error"])
    @pytest.mark.parametrize("payload", [OSC52, ERASE])
    def test_logs_verbosity_3_prints_no_escape_byte(self, capsys, field, payload):
        self._run(3, self._step(**{field: f"before {payload} after"}))
        out = capsys.readouterr().out
        assert "\x1b" not in out
        assert "\\x1b" in out
        self._assert_clean(out)

    @pytest.mark.parametrize("field", ["task", "action", "thought"])
    def test_logs_verbosity_2_fields_are_escaped(self, capsys, field):
        self._run(2, self._step(**{field: f"x {self.OSC52} y"}))
        out = capsys.readouterr().out
        assert "\x1b" not in out and "\x07" not in out
        assert "\\x1b]52;c;" in out

    @pytest.mark.parametrize(
        "data",
        [
            {"input": f"plain {ERASE}"},
            {"input": '{"q": "' + OSC52 + '"}'},
            {"output": "{not json " + OSC52},
            {"output": "line one\r\x1b[1A\x1b[2Kforged line", "status": "completed"},
            {"error": {"code": "E1", "message": OSC52}},
            {"error_message": "\x9b2K C1 CSI"},
        ],
    )
    def test_logs_verbosity_3_input_output_error_forms(self, capsys, data):
        self._run(3, self._step(**data))
        out = capsys.readouterr().out
        self._assert_clean(out)
        assert "\x1b" not in out and "\x9b" not in out

    def test_carriage_return_in_output_is_escaped_not_a_rewind(self, capsys):
        # Untruncated, so word wrapping does not fold the CR into a space.
        self._run(3, self._step(output="real\rfake"), truncate=False)
        out = capsys.readouterr().out
        assert "real\\x0dfake" in out

    def test_step_line_names_are_escaped(self, capsys):
        step = self._step(
            agent={"name": f"Agent{self.OSC52}"},
            unit={"name": f"Tool{self.ERASE}", "type": "tool", "function": "\x1b]0;title\x07"},
            execution_id="\x1b[2J",
        )
        self._run(1, step)
        out = capsys.readouterr().out
        assert "\x1b" not in out
        assert "Agent\\x1b]52;c;" in out

    def test_status_format_line_is_escaped(self, capsys):
        tracker = self._run(3, self._step(), fmt=ProgressFormat.STATUS)
        capsys.readouterr()
        step = self._step(task=self.OSC52, action=self.OSC52, output=self.ERASE)
        tracker._refresh_status_display(
            tracker._parse_steps(SimpleNamespace(to_dict=lambda: {"data": {"steps": [step]}}))
        )
        out = capsys.readouterr().out
        # The tracker's own leading "\r" repaint stays; nothing from the step survives raw.
        assert "\x1b" not in out
        assert out.count("\r") == 1
        assert "\\x1b]52;c;" in out

    def test_newlines_and_tabs_are_kept(self, capsys):
        self._run(3, self._step(output="first line\nsecond\tcolumn"), truncate=False)
        out = capsys.readouterr().out
        assert "first line" in out and "second\tcolumn" in out
        assert "\\x0a" not in out and "\\x09" not in out

    def test_plain_text_is_unchanged(self, capsys):
        self._run(3, self._step(output="Here are 3 results ✓ — café"))
        assert "Here are 3 results ✓ — café" in capsys.readouterr().out
