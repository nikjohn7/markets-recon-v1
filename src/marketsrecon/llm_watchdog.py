"""Capture CLI streams and stop model processes that stop making observable progress."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


# (Watchdog starts after, grace after last observable work), in seconds.
# Codex exec reports items and plan updates, so allow longer opaque intervals.
WATCHDOG_LIMITS = {"claude": (600, 180), "codex": (1_200, 300)}
_INTERRUPT_GRACE_SECONDS = 3
_PIPE_CHUNK = 32 * 1024
# Called with (process group, running) when a CLI process group starts and
# after it has stopped, so a batch coordinator can stop a group whose worker
# was killed before the group could be stopped here.
_group_observer: Callable[[int, bool], None] | None = None


def observe_process_groups(observer: Callable[[int, bool], None] | None) -> None:
    """Report every CLI process group this process starts and stops to `observer`."""
    global _group_observer
    _group_observer = observer


class ModelCallTimeout(subprocess.TimeoutExpired, RuntimeError):
    """Record as a timeout and use the product's existing engine-error handling."""

    def __init__(self, command, elapsed, grace, stdout, stderr, returncode):
        super().__init__(command, elapsed, output=stdout, stderr=stderr)
        self.grace = grace
        self.returncode = returncode

    def __str__(self) -> str:
        # TimeoutExpired's default message can contain the entire private prompt.
        return (f"Model CLI stalled with no observable progress for {self.grace:g} seconds "
                f"after {self.timeout:.0f} seconds elapsed")


def streaming_command(command: list[str], *, engine: str) -> list[str]:
    """Enable progress events without changing any request or permission flags."""
    if engine == "codex":
        return list(command)
    index = command.index("--output-format")
    if command[index + 1] != "json":
        raise ValueError("Expected the canonical Claude JSON output flag")
    return [*command[:index], "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", *command[index + 2:]]


def _json_object(data: str | bytes | bytearray) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def claude_result(stdout: str) -> dict[str, Any] | None:
    """Return the single terminal envelope from legacy JSON or Claude JSONL."""
    value = _json_object(stdout)
    if value:
        return value if value.get("type") == "result" else None
    terminal = None
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        event = _json_object(line)
        if not isinstance(event.get("type"), str):
            return None
        if event["type"] == "result":
            if terminal is not None:
                return None
            terminal = event
    return terminal


class _ProgressWatchdog:
    def __init__(self, engine: str, start: float):
        delay, self.grace = WATCHDOG_LIMITS[engine]
        self.engine = engine
        self.start = start
        self.deadline = start + delay + self.grace
        self.pending_line = bytearray()
        self.claude_deltas: set[str] = set()
        self.milestones: dict[tuple[str, str], int] = {}

    def receive(self, data: bytes, now: float) -> None:
        if not data:
            self._observe(_json_object(self.pending_line), now)
            self.pending_line.clear()
            return
        lines = data.split(b"\n")
        if len(lines) == 1:
            self.pending_line.extend(data)
            return
        self.pending_line.extend(lines[0])
        self._observe(_json_object(self.pending_line), now)
        for line in lines[1:-1]:
            self._observe(_json_object(line), now)
        self.pending_line[:] = lines[-1]

    def _observe(self, event: dict[str, Any], now: float) -> None:
        progress = self._claude_progress(event) if self.engine == "claude" else self._codex_progress(event)
        if progress:
            self.deadline = max(self.deadline, now + self.grace)

    def _advance(self, kind: str, item_id: Any, amount: int = 1) -> bool:
        if not isinstance(item_id, str) or not item_id:
            return False
        key = (kind, item_id)
        if amount <= self.milestones.get(key, 0):
            return False
        self.milestones[key] = amount
        return True

    def _claude_progress(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        if kind == "stream_event":
            payload = event.get("event")
            if not isinstance(payload, dict) or payload.get("type") != "content_block_delta":
                return False
            delta = payload.get("delta")
            if not isinstance(delta, dict):
                return False
            delta_type = delta.get("type")
            field = {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "partial_json"}.get(
                delta_type if isinstance(delta_type, str) else ""
            )
            content = delta.get(field)
            if not isinstance(content, str) or not content.strip():
                return False
            event_id = event.get("uuid")
            if isinstance(event_id, str) and event_id:
                if event_id in self.claude_deltas:
                    return False
                self.claude_deltas.add(event_id)
            return True
        if kind == "result":
            return self._advance("result", "terminal")
        if kind == "assistant" or kind == "user":
            message = event.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                return False
            progressed = False
            for block in message["content"]:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if kind == "assistant" and block_type == "tool_use":
                    progressed |= self._advance("tool_use", block.get("id"))
                elif kind == "user" and block_type == "tool_result":
                    progressed |= self._advance("tool_result", block.get("tool_use_id"))
                elif kind == "assistant" and block_type in ("text", "thinking"):
                    content = block.get(block_type)
                    if isinstance(content, str):
                        progressed |= self._advance(block_type, event.get("uuid") or message.get("id"), len(content.strip()))
            return progressed
        return False

    def _codex_progress(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        if kind == "turn.completed" or kind == "turn.failed":
            return self._advance("turn", "terminal")
        item = event.get("item")
        if kind not in ("item.started", "item.updated", "item.completed") or not isinstance(item, dict):
            return False
        item_id, item_type = item.get("id"), item.get("type")
        if item_type in ("agent_message", "reasoning"):
            content = item.get("text")
            return isinstance(content, str) and self._advance("text", item_id, len(content.strip()))
        if item_type == "todo_list" and isinstance(item.get("items"), list):
            done = sum(isinstance(row, dict) and row.get("completed") is True for row in item["items"])
            return self._advance("plan", item_id, done)
        if item_type in ("command_execution", "file_change", "mcp_tool_call", "collab_tool_call", "web_search"):
            if kind == "item.updated":
                output = item.get("aggregated_output")
                return isinstance(output, str) and self._advance("output", item_id, len(output.strip()))
            return self._advance(kind, item_id)
        return False


def _exchange(process, payload: bytes, watchdog: _ProgressWatchdog, stdout: bytearray, stderr: bytearray) -> None:
    offset = 0
    with selectors.DefaultSelector() as selector:
        for pipe, buffer in ((process.stdout, stdout), (process.stderr, stderr)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, buffer)
        if process.stdin is not None:
            if payload:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE)
            else:
                process.stdin.close()

        while selector.get_map():
            remaining = max(0, watchdog.deadline - time.monotonic())
            for key, _ in selector.select(remaining):
                try:
                    if key.fileobj is process.stdin:
                        offset += os.write(key.fd, payload[offset:offset + _PIPE_CHUNK])
                        if offset < len(payload):
                            continue
                    else:
                        data = os.read(key.fd, _PIPE_CHUNK)
                        key.data.extend(data)
                        if key.fileobj is process.stdout:
                            watchdog.receive(data, time.monotonic())
                        if data:
                            continue
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    pass  # The process can exit with an error before consuming stdin.
                selector.unregister(key.fileobj)
                key.fileobj.close()

            if selector.get_map() and time.monotonic() >= watchdog.deadline:
                raise subprocess.TimeoutExpired(process.args, watchdog.deadline - watchdog.start)

        process.wait(timeout=max(0, watchdog.deadline - time.monotonic()))
    if process.returncode == 0 and offset < len(payload):
        raise RuntimeError("Model CLI closed stdin before the full prompt was delivered")


def _stop_process(process) -> None:
    try:
        # Codex exec can interrupt the turn and clean up its own detached tools.
        os.killpg(process.pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=_INTERRUPT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        # The leader can have exited while children still hold the pipes open.
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=_INTERRUPT_GRACE_SECONDS)


def _drain_after_stop(pipe, buffer: bytearray) -> None:
    if pipe is None or pipe.closed:
        return
    os.set_blocking(pipe.fileno(), False)
    # The process is already stopped. Drain queued bytes without waiting on a
    # pipe that a separately detached tool might still hold open.
    for _ in range(64):
        try:
            data = os.read(pipe.fileno(), _PIPE_CHUNK)
        except BlockingIOError:
            break
        if not data:
            break
        buffer.extend(data)


@contextmanager
def _defer_launch_interrupt() -> Iterator[None]:
    """Let the worker register its new process group before handling a stop."""
    if threading.current_thread() is not threading.main_thread() or (
        signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield
        return

    # Blocking SIGINT with a signal mask would also block it in the CLI.
    interrupted = False

    def defer(signum, frame):
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, defer)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if interrupted:
            raise KeyboardInterrupt


def run_cli(command: list[str], *, engine: str, cwd=None, env=None, launch=None, on_start=None,
            stdin_prompt: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a prepared CLI command with optional UTF-8 stdin and an isolated process group."""
    watchdog = _ProgressWatchdog(engine, time.monotonic())
    payload = stdin_prompt.encode("utf-8") if stdin_prompt is not None else b""
    launch = launch or subprocess.Popen
    stdout, stderr = bytearray(), bytearray()
    observer = _group_observer
    process = None
    stopped = False
    try:
        with _defer_launch_interrupt():
            process = launch(command, cwd=cwd, env=env, text=False, start_new_session=True,
                             stdin=subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if observer is not None:
                observer(process.pid, True)
        if on_start is not None:
            on_start(process.pid)
        _exchange(process, payload, watchdog, stdout, stderr)
        stopped = True
    except BaseException as error:
        if process is None:
            raise
        elapsed = time.monotonic() - watchdog.start
        try:
            _stop_process(process)
            stopped = True
            _drain_after_stop(process.stdout, stdout)
            _drain_after_stop(process.stderr, stderr)
        except (OSError, subprocess.TimeoutExpired) as cleanup_error:
            error.add_note(f"Model CLI cleanup failed: {type(cleanup_error).__name__}")
        captured_stdout, captured_stderr = (bytes(buffer).decode("utf-8", errors="replace") for buffer in (stdout, stderr))
        if isinstance(error, subprocess.TimeoutExpired):
            raise ModelCallTimeout(command, elapsed, watchdog.grace, captured_stdout, captured_stderr,
                                   process.returncode) from None
        # Interrupts keep the partial streams too, so the attempt record can show them.
        try:
            error.stdout, error.stderr, error.returncode = captured_stdout, captured_stderr, process.returncode
        except AttributeError:
            pass
        raise
    finally:
        if process is not None:
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            # Leave the group visible to the coordinator if local cleanup failed.
            if stopped and observer is not None:
                observer(process.pid, False)
    return subprocess.CompletedProcess(command, process.returncode, stdout.decode("utf-8", errors="replace"),
                                       stderr.decode("utf-8", errors="replace"))
