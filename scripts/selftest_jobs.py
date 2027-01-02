#!/usr/bin/env python3
"""selftest_jobs.py — prove the jarvis-shell job model end to end.

Issue #66: execute_command runs one synchronous child with a closed stdin, so a
genuinely interactive command (a wizard, a REPL, an installer with no -y) can
never be answered there. run_job gives such commands a second path: a named job
under a real PTY whose detached holder outlives any single tool call — every
tool call spawns a fresh server process (one-shot dmcp lifecycle), so the job's
handle lives on the filesystem — with send_input / read_output / kill_job
addressing the job from later calls.

This self-test drives servers/jarvis-shell/server.py over REAL stdio JSON-RPC
(initialize, tools/list, tools/call). No mocks: a real PTY, a real prompting
command, real Unix sockets, real signals.

  1. run_job of a genuinely prompting command BLOCKS; a SECOND, separate
     server process delivers send_input; run_job then returns a transcript
     carrying both the prompt and the post-answer output.
  2. While run_job is blocked, the first server's stderr already carries the
     prompt text — the live stream a dispatch REMIND tail would surface.
  3. read_output works mid-run and after exit; exit codes propagate; kill_job
     tears down a sleeping command's whole process group.
  4. Job names that are not a clean path component are rejected — including
     a newline-suffixed name, which a $-anchored regex would admit; a
     duplicate live job is refused; send_input to an unknown or finished job
     errors legibly; run_job's timeout kills and reports.
  5. The startup sweep removes crashed-holder residue and >24h-old finished
     jobs, and leaves young or live job dirs alone. Before a crashed job's
     dir is removed — by the sweep or by run_job name reuse — its
     still-running process group is signalled: child.pid in that dir was the
     only handle left to it.
  6. A holder that comes up wedged — alive but never signalling ready —
     fails run_job startup within the ready timeout and is killed, instead
     of blocking the call forever on the ready pipe.
  7. The two server.py files keep their on-main relationship: the system
     server is the user server minus the open_app feature (plus its own
     serverInfo name line), and every job-model block is byte-identical in
     both.
  8. Both manifests declare run_job's reminder need (issue #68): `blocking`
     and `suggestedRemindAfter` on the run_job tool entry only, agreeing
     across the two manifests, with the tool descriptions telling a caller to
     set remind_after even if it never reads the fields.
  9. Output is sterilized at read time and bounded (issue #69): a carriage-
     return progress bar renders as its final visible state, ANSI and control
     noise is gone, runs of identical lines fold into a count — while out.log
     on disk stays byte-exact, so nothing is destroyed. read_output's
     tail/offset window clamps instead of erroring, run_job's transcript is
     capped with a truncation marker naming the read_output call that
     fetches the omitted head, and the live stderr stream gets the same
     treatment (it is the same flood one hop later). An escape sequence is
     consumed whole — including the charset designations every ncurses
     program emits, whose final byte would otherwise land on the prompt line
     as text — and cursor motion stops at a right margin, so naming a column
     cannot turn a dozen bytes into hundreds of megabytes of padding.
 10. sudo in a job asks through the host's askpass program: with
     SUDO_ASKPASS set, the job's `sudo` runs the real one with -A (a stand-in
     sudo here, first on PATH; the real one never runs), and without it, or
     with an askpass that cannot run, sudo is left alone. While run_job
     runs, the job's processes descend from the server process that started
     it, which is how a host's askpass relay tells this job's sudo from
     anyone else's.
 11. What a call starts ends with the call. A job whose call goes away
     before it ends (the server's stdin hung up, the server got SIGTERM, or
     it was SIGKILLed) is stopped by its watcher, Ctrl+C first, with a note
     in its log; an execute_command or execute_script command likewise, by
     its guardian. The stop escalates to SIGTERM and SIGKILL for a command
     that ignores the earlier signal. A call that ends normally stops
     nothing: no note, and a command's background child keeps running.

Offline, stdlib only.

Usage:
  python3 scripts/selftest_jobs.py
"""
import difflib
import io
import json
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

# JOBS_SELFTEST_TREE lets the PR gate point this script at a different
# tree than the one it was loaded from: the test logic runs from the base
# branch while the servers under test come from the PR head, so a PR
# cannot edit a server and this self-test together to make the edit
# invisible. Unset, everything resolves to this checkout as before.
REPO = pathlib.Path(
    os.environ.get("JOBS_SELFTEST_TREE")
    or pathlib.Path(__file__).resolve().parent.parent
).resolve()
USER_SERVER = REPO / "servers" / "jarvis-shell" / "server.py"
SYSTEM_SERVER = REPO / "servers" / "jarvis-shell-system" / "server.py"
USER_MANIFEST = REPO / "servers" / "jarvis-shell" / "manifest.json"
SYSTEM_MANIFEST = REPO / "servers" / "jarvis-shell-system" / "manifest.json"

FAILURES = []


def check(condition, description):
    print(f"    {'ok  ' if condition else 'FAIL'}  {description}")
    if not condition:
        FAILURES.append(description)


# ---------------------------------------------------------------------------
# A real server process on real pipes
# ---------------------------------------------------------------------------

class Server:
    """One server.py process; JSON-RPC over stdin/stdout, stderr accumulated."""

    def __init__(self, env, server_path=USER_SERVER):
        self.proc = subprocess.Popen(
            [sys.executable, str(server_path)],
            cwd=str(server_path.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.responses = {}
        self.bad_stdout = []
        self.stderr_buf = bytearray()
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self.bad_stdout.append(line)
                continue
            self.responses[msg.get("id")] = msg

    def _pump_stderr(self):
        fd = self.proc.stderr.fileno()
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            self.stderr_buf.extend(chunk)

    def stderr_text(self):
        return bytes(self.stderr_buf).decode(errors="replace")

    def send(self, req_id, method, params):
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self.proc.stdin.write((json.dumps(req) + "\n").encode())
        self.proc.stdin.flush()

    def send_call(self, req_id, name, arguments):
        self.send(req_id, "tools/call", {"name": name, "arguments": arguments})

    def wait(self, req_id, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if req_id in self.responses:
                return self.responses[req_id]
            time.sleep(0.05)
        raise TimeoutError(f"no response for id {req_id} within {timeout}s")

    def call(self, req_id, name, arguments, timeout=20):
        """tools/call and wait; returns (isError, payload dict)."""
        self.send_call(req_id, name, arguments)
        msg = self.wait(req_id, timeout)
        result = msg["result"]
        return result.get("isError", False), json.loads(result["content"][0]["text"])

    def initialize(self):
        self.send(0, "initialize", {})
        return self.wait(0)

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        check(not self.bad_stdout, "server stdout carried only JSON-RPC lines")


def wait_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


# ---------------------------------------------------------------------------
# 1+2+3a: a prompting command, answered from a second server process
# ---------------------------------------------------------------------------

def interactive_tests(env, root):
    print("  interactive_round_trip")
    prompt_cmd = (
        shlex.quote(sys.executable)
        + """ -c 'name = input("What is your name? "); print("Hello, " + name)'"""
    )

    first = Server(env)
    first.initialize()
    first.send_call(2, "run_job", {"command": prompt_cmd, "job": "greet"})

    seen = wait_until(lambda: b"What is your name?" in bytes(first.stderr_buf))
    check(seen, "prompt text appears LIVE on the blocked server's stderr")
    check(2 not in first.responses, "run_job is still blocked while the prompt is up")

    second = Server(env)
    second.initialize()
    is_err, payload = second.call(1, "read_output", {"job": "greet"})
    check(not is_err and payload.get("state") == "running", "read_output mid-run reports state 'running'")
    check("What is your name?" in payload.get("output", ""), "read_output mid-run carries the prompt")
    check("exit_code" not in payload, "read_output mid-run carries no exit code yet")

    is_err, payload = second.call(2, "send_input", {"job": "greet", "text": "Alice\n"})
    check(not is_err and payload.get("success") is True, "send_input from a SECOND server process succeeds")
    check(payload.get("delivered_bytes") == 6, "send_input confirms the delivered byte count")
    second.close()

    msg = first.wait(2)
    payload = json.loads(msg["result"]["content"][0]["text"])
    check(payload.get("success") is True, "run_job returns success once the job exits")
    check(payload.get("exit_code") == 0, "run_job reports exit code 0")
    check(payload.get("job") == "greet", "run_job reports the job name")
    transcript = payload.get("transcript", "")
    check("What is your name?" in transcript, "transcript carries the prompt")
    check("Hello, Alice" in transcript, "transcript carries the post-answer output")
    check("Hello, Alice" in first.stderr_text(), "stderr stream carried the post-answer output too")
    first.close()

    print("  after_exit")
    third = Server(env)
    third.initialize()
    is_err, payload = third.call(1, "read_output", {"job": "greet"})
    check(not is_err and payload.get("state") == "exited", "read_output after exit reports state 'exited'")
    check(payload.get("exit_code") == 0, "read_output after exit carries the exit code")
    check("Hello, Alice" in payload.get("output", ""), "read_output after exit carries the full output")

    is_err, payload = third.call(2, "send_input", {"job": "greet", "text": "again\n"})
    check(is_err, "send_input to a finished job is an error")
    check("already exited" in payload.get("error", ""), "finished-job error says the job already exited")
    third.close()


# ---------------------------------------------------------------------------
# send_input presses Enter after the text unless told not to
# ---------------------------------------------------------------------------

def enter_tests(env):
    """A model answered pacman's "[Y/n]" with "y" alone, and the y sat in the
    line buffer until a second call sent Enter (Project-JARVIS, 2026-12-05)."""
    print("  enter")
    answer_cmd = (
        shlex.quote(sys.executable)
        + """ -c 'print("got:" + input("Proceed? [Y/n] "))'"""
    )
    for i, (args, sent, said) in enumerate(
        [
            ({"text": "y"}, 2, "y alone gets Enter"),
            ({"text": "y\n"}, 2, "text ending in a newline gets no second one"),
            ({"text": "y", "enter": True}, 2, "enter true is the default"),
        ]
    ):
        job = f"yn{i}"
        first = Server(env)
        first.initialize()
        first.send_call(2, "run_job", {"command": answer_cmd, "job": job})
        check(wait_until(lambda: b"Proceed?" in bytes(first.stderr_buf)), f"{job}: prompt up")
        second = Server(env)
        second.initialize()
        is_err, payload = second.call(1, "send_input", {"job": job, **args})
        second.close()
        check(not is_err and payload.get("delivered_bytes") == sent, f"send_input: {said}")
        check("Enter pressed" in payload.get("result", ""), f"{job}: the result says Enter was pressed")
        msg = first.wait(2)
        transcript = json.loads(msg["result"]["content"][0]["text"]).get("transcript", "")
        check("got:y" in transcript, f"{job}: the program read the answer")
        first.close()

    print("  enter_false")
    key_cmd = (
        shlex.quote(sys.executable)
        + """ -c 'import sys,tty; tty.setcbreak(0); print("key? ", end="", flush=True); print("got:" + sys.stdin.read(1))'"""
    )
    first = Server(env)
    first.initialize()
    first.send_call(2, "run_job", {"command": key_cmd, "job": "onekey"})
    check(wait_until(lambda: b"key?" in bytes(first.stderr_buf)), "onekey: prompt up")
    second = Server(env)
    second.initialize()
    is_err, payload = second.call(1, "send_input", {"job": "onekey", "text": "q", "enter": False})
    check(not is_err and payload.get("delivered_bytes") == 1, "enter false sends the text alone")
    check("without Enter" in payload.get("result", ""), "the result says no Enter was pressed")
    is_err, payload = second.call(2, "send_input", {"job": "onekey", "text": "q", "enter": "no"})
    check(is_err and "true or false" in payload.get("error", ""), "a non-boolean enter is refused")
    second.close()
    msg = first.wait(2)
    transcript = json.loads(msg["result"]["content"][0]["text"]).get("transcript", "")
    check("got:q" in transcript, "onekey: the program read the single key")
    first.close()


# ---------------------------------------------------------------------------
# 3b: exit codes propagate; a finished name can be reused
# ---------------------------------------------------------------------------

def exit_code_tests(env):
    print("  exit_codes")
    srv = Server(env)
    srv.initialize()
    is_err, payload = srv.call(1, "run_job", {"command": "echo out; exit 7", "job": "rc"})
    check(is_err, "a non-zero job is reported as an error result")
    check(payload.get("exit_code") == 7, "the job's exit code propagates verbatim")
    check("out" in payload.get("transcript", ""), "the failing job's transcript is still returned")

    is_err, payload = srv.call(2, "run_job", {"command": "exit 0", "job": "rc"})
    check(not is_err and payload.get("exit_code") == 0, "a finished job's name can be reused")
    srv.close()


# ---------------------------------------------------------------------------
# 3c + 4a: duplicate live job refused; kill_job takes the whole process group
# ---------------------------------------------------------------------------

def kill_tests(env, root):
    print("  kill_and_duplicates")
    first = Server(env)
    first.initialize()
    # 'sleep 300; echo woke' keeps sh alive as the group leader with sleep as a
    # child in the same group — the group kill must take both.
    first.send_call(2, "run_job", {"command": "sleep 300; echo woke", "job": "snooze"})
    child_pid_file = pathlib.Path(root) / "jarvis-shell" / "snooze" / "child.pid"
    check(wait_until(child_pid_file.exists), "the job's process-group id is on disk")
    pgid = int(child_pid_file.read_text())

    def group_alive():
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    check(group_alive(), "the sleeping command's process group is alive")

    second = Server(env)
    second.initialize()
    is_err, payload = second.call(1, "run_job", {"command": "echo dup", "job": "snooze"})
    check(is_err, "run_job refuses a job name with a live holder")
    check("still running" in payload.get("error", ""), "duplicate-job error names the live job")

    is_err, payload = second.call(2, "kill_job", {"job": "snooze"})
    check(not is_err and payload.get("state") == "exited", "kill_job reports the job exited")
    check("SIGTERM" in payload.get("result", ""), "kill_job reports the signal that did it")

    msg = first.wait(2)
    run_payload = json.loads(msg["result"]["content"][0]["text"])
    check(run_payload.get("success") is False, "the killed run_job returns failure")
    check(run_payload.get("exit_code") == -signal.SIGTERM, "the killed run_job reports death by SIGTERM")
    check(wait_until(lambda: not group_alive(), timeout=5), "the WHOLE process group is gone after kill_job")

    is_err, payload = second.call(3, "kill_job", {"job": "snooze"})
    check(not is_err and "nothing to kill" in payload.get("result", ""), "kill_job on a finished job is a legible no-op")
    is_err, payload = second.call(4, "kill_job", {"job": "no-such-job"})
    check(is_err and "Unknown job" in payload.get("error", ""), "kill_job on an unknown job errors legibly")
    second.close()
    first.close()


# ---------------------------------------------------------------------------
# 4b: name validation, unknown jobs, timeout
# ---------------------------------------------------------------------------

def validation_tests(env):
    print("  validation")
    srv = Server(env)
    srv.initialize()
    bad_names = ["../evil", "a/b", "..", ".", "", "a b", "a" * 65, "jäb", "evil\n", "..\n"]
    for i, name in enumerate(bad_names, start=1):
        is_err, payload = srv.call(i, "run_job", {"command": "echo x", "job": name})
        check(
            is_err and "Invalid job name" in payload.get("error", ""),
            f"run_job rejects job name {name!r}",
        )
    is_err, payload = srv.call(20, "send_input", {"job": "../evil", "text": "x\n"})
    check(is_err and "Invalid job name" in payload.get("error", ""), "send_input rejects a traversal job name")
    is_err, payload = srv.call(21, "send_input", {"job": "ghost", "text": "x\n"})
    check(is_err and "Unknown job" in payload.get("error", ""), "send_input to an unknown job errors legibly")
    is_err, payload = srv.call(22, "send_input", {"job": "rc", "text": ""})
    check(is_err and "non-empty" in payload.get("error", ""), "send_input requires non-empty text")
    is_err, payload = srv.call(23, "read_output", {"job": "ghost"})
    check(is_err and "Unknown job" in payload.get("error", ""), "read_output on an unknown job errors legibly")

    is_err, payload = srv.call(24, "run_job", {"command": "sleep 60", "job": "slowpoke", "timeout": 1.5}, timeout=30)
    check(is_err and payload.get("success") is False, "a timed-out job is reported as failure")
    check(payload.get("exit_code") == -1, "timeout reports exit_code -1, matching execute_command")
    check("timed out" in payload.get("error", ""), "timeout error says the job timed out")
    srv.close()


# ---------------------------------------------------------------------------
# 5: the startup sweep
# ---------------------------------------------------------------------------

def sweep_tests(env, root):
    print("  stale_sweep")
    jobs_root = pathlib.Path(root) / "jarvis-shell"
    jobs_root.mkdir(mode=0o700, exist_ok=True)

    probe = subprocess.Popen([sys.executable, "-c", "pass"])
    probe.wait()
    dead_pid = probe.pid

    old = time.time() - 3600
    ancient = time.time() - 25 * 3600

    crashed = jobs_root / "swp_crashed"
    crashed.mkdir(mode=0o700)
    (crashed / "holder.pid").write_text(str(dead_pid))
    (crashed / "out.log").write_text("half-done\n")
    os.utime(crashed, (old, old))

    finished_old = jobs_root / "swp_finished_old"
    finished_old.mkdir(mode=0o700)
    (finished_old / "status").write_text("0")
    os.utime(finished_old / "status", (ancient, ancient))

    finished_new = jobs_root / "swp_finished_new"
    finished_new.mkdir(mode=0o700)
    (finished_new / "status").write_text("0")

    infant = jobs_root / "swp_infant"
    infant.mkdir(mode=0o700)

    # The sweep runs before the server reads its first request, so once
    # initialize has answered, the sweep is already done.
    srv = Server(env)
    srv.initialize()
    check(not crashed.exists(), "sweep removes a dead-holder dir with no status")
    check(not finished_old.exists(), "sweep removes a finished dir older than 24h")
    check(finished_new.exists(), "sweep keeps a recently finished dir")
    check(infant.exists(), "sweep keeps a young dir (grace for a job being born)")
    srv.close()
    shutil.rmtree(finished_new, ignore_errors=True)
    shutil.rmtree(infant, ignore_errors=True)


# ---------------------------------------------------------------------------
# 5b: a crashed holder's process group is signalled before its dir is removed
# ---------------------------------------------------------------------------

def crashed_holder_tests(env, root):
    print("  crashed_holder_release")
    jobs_root = pathlib.Path(root) / "jarvis-shell"

    def group_alive(pgid):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    def start_and_crash(server, job):
        """run_job a sleeper, SIGKILL its holder, return (job_dir, pgid).

        The sleeper ignores HUP: a dead holder closes the PTY master, whose
        hangup kills a well-behaved command — the runaway case is precisely a
        command that survives it, like anything daemonizing.
        """
        server.send_call(2, "run_job", {"command": "trap '' HUP; sleep 300", "job": job})
        job_dir = jobs_root / job
        check(wait_until((job_dir / "child.pid").exists), f"job '{job}' recorded its process group")
        pgid = int((job_dir / "child.pid").read_text())
        os.kill(int((job_dir / "holder.pid").read_text()), signal.SIGKILL)
        msg = server.wait(2)
        payload = json.loads(msg["result"]["content"][0]["text"])
        check(payload.get("success") is False, f"run_job of '{job}' reports the crashed holder")
        check("holder died" in payload.get("error", ""), f"crashed-holder error for '{job}' is legible")
        check(group_alive(pgid), f"the command of '{job}' outlives its dead holder")
        return job_dir, pgid

    first = Server(env)
    first.initialize()
    job_dir, pgid = start_and_crash(first, "orphan")
    first.close()
    # Backdate past the sweep grace so a fresh server start sweeps the dir.
    old = time.time() - 3600
    os.utime(job_dir, (old, old))
    sweeper = Server(env)
    sweeper.initialize()
    check(not job_dir.exists(), "sweep removes the crashed job's dir")
    check(
        wait_until(lambda: not group_alive(pgid), timeout=5),
        "sweep kills the crashed job's process group before dropping child.pid",
    )
    sweeper.close()

    second = Server(env)
    second.initialize()
    job_dir, pgid = start_and_crash(second, "reuse")
    is_err, payload = second.call(3, "run_job", {"command": "echo fresh", "job": "reuse"})
    check(not is_err and payload.get("exit_code") == 0, "a crashed job's name can be reused")
    check("fresh" in payload.get("transcript", ""), "the reused name runs the new command")
    check(
        wait_until(lambda: not group_alive(pgid), timeout=5),
        "name reuse kills the crashed job's old process group before dropping child.pid",
    )
    second.close()


# ---------------------------------------------------------------------------
# 6: a wedged holder cannot block run_job startup forever
# ---------------------------------------------------------------------------

def spawn_timeout_tests(root):
    print("  spawn_holder_timeout")
    import importlib.util

    spec = importlib.util.spec_from_file_location("jarvis_shell_under_test", USER_SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    job_dir = pathlib.Path(root) / "jarvis-shell" / "wedged"
    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def wedged_holder(holder_dir, command, ready_fd):
        # Alive but wedged mid-setup: records its pid (real startup order),
        # then hangs without ever touching the ready pipe.
        mod._write_file(mod._job_file(holder_dir, mod._JOB_HOLDER_PID), str(os.getpid()))
        time.sleep(30)

    mod._holder_main = wedged_holder
    mod._JOB_HOLDER_READY_TIMEOUT_SECS = 1

    started = time.monotonic()
    err_text = None
    try:
        mod._spawn_holder(str(job_dir), "true")
    except RuntimeError as exc:
        err_text = str(exc)
    elapsed = time.monotonic() - started

    check(err_text is not None, "a holder that never signals ready fails startup")
    check(elapsed < 5, "the ready timeout is honored instead of a blocking read")
    check("did not become ready" in (err_text or ""), "the startup error is legible")
    holder_pid = int((job_dir / "holder.pid").read_text())
    check(
        wait_until(lambda: not mod._pid_alive(holder_pid), timeout=5),
        "the wedged holder is killed, not left running",
    )
    shutil.rmtree(job_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 7: the two server files keep their relationship
# ---------------------------------------------------------------------------

def extract_block(text, header):
    """Return the source of the top-level def whose signature starts with header."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(header))
    end = start + 1
    while end < len(lines) and (lines[end].startswith((" ", "\t")) or lines[end] == ""):
        end += 1
    while end > start + 1 and lines[end - 1] == "":
        end -= 1
    return "\n".join(lines[start:end])


def extract_tool_entry(text, name):
    """Return the TOOLS list element (a 4-space-indented dict) for one tool."""
    lines = text.splitlines()
    idx = next(i for i, ln in enumerate(lines) if ln.strip() == f'"name": "{name}",')
    start = idx
    while lines[start] != "    {":
        start -= 1
    end = idx
    while lines[end] != "    },":
        end += 1
    return "\n".join(lines[start : end + 1])


JOB_FUNCTION_HEADERS = [
    "def _jobs_unsupported(",
    "def _jobs_root(",
    "def _ensure_jobs_root(",
    "def _job_file(",
    "def _read_int(",
    "def _write_file(",
    "def _pid_alive(",
    "def _job_state(",
    "def _read_job_log(",
    "class _TerminalLines:",
    "def _render_lines(",
    "def _collapse_repeats(",
    "def _sterilize(",
    "def _output_window(",
    "def _optional_count(",
    "def _job_transcript(",
    "class _LiveStream:",
    "def _holder_relay(",
    "def _holder_main(",
    "def _spawn_holder(",
    "def _write_sudo_askpass(",
    "def _stream_job_output(",
    "def _job_name_error(",
    "def _job_response(",
    "def _job_error(",
    "def _group_alive(",
    "def _terminate_job(",
    "def _release_crashed_job(",
    "def _call_run_job(",
    "def _call_send_input(",
    "def _call_read_output(",
    "def _call_kill_job(",
    "def _sweep_stale_jobs(",
    "def main(",
]

JOB_TOOLS = ["run_job", "send_input", "read_output", "kill_job"]


def identity_tests(env):
    print("  server_identity")
    user_src = USER_SERVER.read_text()
    system_src = SYSTEM_SERVER.read_text()

    for header in JOB_FUNCTION_HEADERS:
        check(
            extract_block(user_src, header) == extract_block(system_src, header),
            f"{header[:-1]!r} body is byte-identical in both servers",
        )
    for tool in JOB_TOOLS:
        check(
            extract_tool_entry(user_src, tool) == extract_tool_entry(system_src, tool),
            f"TOOLS entry for {tool!r} is byte-identical in both servers",
        )

    # On main the system server is the user server minus the open_app feature:
    # user-only deletions are that feature, the single replaced line is the
    # serverInfo name, and the system file must add nothing of its own — so an
    # edit to shared logic in only one file cannot land.
    matcher = difflib.SequenceMatcher(
        a=user_src.splitlines(), b=system_src.splitlines(), autojunk=False
    )
    inserts = []
    replaces = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            inserts.append((j1, j2))
        elif tag == "replace":
            replaces.append((i1, i2, j1, j2))
    check(not inserts, "the system server adds no lines the user server lacks")
    replace_is_server_info = (
        len(replaces) == 1
        and replaces[0][1] - replaces[0][0] == 1
        and replaces[0][3] - replaces[0][2] == 1
        and '"serverInfo"' in user_src.splitlines()[replaces[0][0]]
    )
    check(replace_is_server_info, "the only divergent line is the serverInfo name")

    print("  tools_list")
    user_tools = {}
    system_tools = {}
    for path, into in ((USER_SERVER, user_tools), (SYSTEM_SERVER, system_tools)):
        srv = Server(env, server_path=path)
        srv.initialize()
        srv.send(1, "tools/list", {})
        for tool in srv.wait(1)["result"]["tools"]:
            into[tool["name"]] = tool
        srv.close()
    check(
        set(user_tools) - set(system_tools) == {"open_app"},
        "tools/list differs only by open_app",
    )
    for tool in JOB_TOOLS:
        check(tool in user_tools and tool in system_tools, f"both servers expose {tool}")
        if tool in user_tools and tool in system_tools:
            check(user_tools[tool] == system_tools[tool], f"{tool} schema agrees across servers")
    for tool in JOB_TOOLS:
        desc = user_tools.get(tool, {}).get("description", "")
        check(bool(desc), f"{tool} has a description for the LLM")
    run_desc = user_tools.get("run_job", {}).get("description", "")
    check("send_input" in run_desc, "run_job description spells out the send_input loop")
    check("never guess" in run_desc, "run_job description forbids guessing input")
    check("remind_after" in run_desc, "run_job description tells the caller to set remind_after")


# ---------------------------------------------------------------------------
# 8: the manifests declare run_job's reminder need
# ---------------------------------------------------------------------------

def manifest_blocking_tests():
    """run_job carries `blocking` + `suggestedRemindAfter` in both manifests.

    run_job parks for as long as the command waits on input, so a task
    dispatched without a reminder never reports that a prompt is up. The two
    manifest keys are how the tool says that to an orchestrator that reads
    manifests; the description says it to a model that does not.
    """
    print("  manifest_blocking_fields")
    manifests = {
        "jarvis-shell": json.loads(USER_MANIFEST.read_text()),
        "jarvis-shell-system": json.loads(SYSTEM_MANIFEST.read_text()),
    }
    values = {}
    for tag, doc in manifests.items():
        tools = {t["name"]: t for t in doc.get("tools", [])}
        run_job = tools.get("run_job", {})
        check(run_job.get("blocking") is True, f"{tag}: run_job declares blocking: true")
        interval = run_job.get("suggestedRemindAfter")
        check(
            isinstance(interval, int) and not isinstance(interval, bool) and interval > 0,
            f"{tag}: run_job's suggestedRemindAfter is a positive integer",
        )
        values[tag] = (run_job.get("blocking"), interval)
        check(
            "remind_after" in run_job.get("description", ""),
            f"{tag}: run_job's manifest description tells the caller to set remind_after",
        )
        # Only run_job blocks. send_input / read_output / kill_job all return
        # at once, and marking them would have an orchestrator schedule
        # reminders for calls that were never going to wait.
        for name, tool in tools.items():
            if name == "run_job":
                continue
            check(
                "blocking" not in tool,
                f"{tag}: {name} does not claim to block",
            )
    check(
        values["jarvis-shell"] == values["jarvis-shell-system"],
        "both manifests declare the same blocking / suggestedRemindAfter values",
    )


# ---------------------------------------------------------------------------
# 9a: sterilization, as a pure function on hand-built terminal output
# ---------------------------------------------------------------------------

# Each case is (label, raw bytes a command wrote to its PTY, what a terminal
# would have shown). The overwrite cases are the load-bearing ones: a bare
# carriage return moves the cursor and nothing more, so a short redraw leaves
# the tail of a longer line visible — which is exactly what a terminal shows —
# and only an explicit erase wipes it.
STERILIZE_CASES = [
    ("CRLF normalizes to LF", "a\r\nb\r\n", "a\nb\n"),
    ("a redraw renders as its final visible state", "10%\r20%\r100% done\n", "100% done\n"),
    (
        "a SHORT redraw does not erase the longer line under it",
        "downloading big-file.tar\rdone\n",
        "doneloading big-file.tar\n",
    ),
    (
        "...unless the program clears to end of line",
        "downloading big-file.tar\rdone\x1b[K\n",
        "done\n",
    ),
    ("erase-whole-line drops what came before it", "junk\x1b[2K\rfresh\n", "fresh\n"),
    ("SGR colour is stripped", "\x1b[1;32mOK\x1b[0m\n", "OK\n"),
    ("an OSC title sequence is stripped", "\x1b]0;my title\x07hello\n", "hello\n"),
    ("BEL is dropped and backspace erases", "abc\x07\bX\n", "abX\n"),
    ("cursor-left is honoured like a backspace", "abcdef\x1b[3DXYZ\n", "abcXYZ\n"),
    ("column-absolute is honoured", "abcdef\x1b[1GZ\n", "Zbcdef\n"),
    ("cursor-forward pads the gap it skips", "ab\x1b[3Cx\n", "ab   x\n"),
    # ESC + intermediate + FINAL byte. `\x1b(B\x1b[m` is verbatim what terminfo
    # gives for xterm/screen/tmux sgr0, so `tput sgr0` and every ncurses
    # program put one of these directly in front of the next thing written —
    # which, for a job waiting on an answer, is the prompt the model must read.
    ("terminfo's sgr0 prefix leaves nothing behind", "\x1b(B\x1b[mPassword: ", "Password: "),
    ("a charset designation is consumed whole", "\x1b(0qq\x1b(Bdone\n", "qqdone\n"),
    ("DEC screen alignment is not a two-byte sequence", "\x1b#8abc\n", "abc\n"),
    ("selecting UTF-8 is not a two-byte sequence", "\x1b%Gabc\n", "abc\n"),
    ("a multi-intermediate designation is consumed whole", "\x1b$(Cwide\n", "wide\n"),
    # ...while the two-byte forms must still be exactly two bytes: over-eager
    # consumption would eat the text after a save/restore-cursor pair.
    ("save/restore cursor stays two bytes", "\x1b7saved\x1b8\n", "saved\n"),
    ("reverse index stays two bytes", "\x1bMup\n", "up\n"),
    # A CSI parameter is bytes the command chose to write: '²' is isdigit but
    # not isdecimal, and int() refuses it.
    ("a non-decimal digit parameter is not a crash", "junk\x1b[\xb2K\rfresh\n", "fresh\n"),
    (
        "a trailing prompt survives verbatim",
        "Setting up\r\nContinue? [Y/n] ",
        "Setting up\nContinue? [Y/n] ",
    ),
    ("empty output stays empty", "", ""),
    ("a log with no trailing newline keeps its last line", "one\ntwo", "one\ntwo"),
    ("a run of three identical lines is left alone", "x\nx\nx\ny\n", "x\nx\nx\ny\n"),
    (
        "a longer run folds into the line plus a count",
        "x\nx\nx\nx\ny\n",
        "x\n[jarvis-shell] previous line repeated 3 more times\ny\n",
    ),
]


def load_server_module(path, name):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sterilize_unit_tests():
    print("  sterilize_unit")
    user = load_server_module(USER_SERVER, "shell_user_sterilize")
    system = load_server_module(SYSTEM_SERVER, "shell_system_sterilize")

    for label, raw, expected in STERILIZE_CASES:
        check(user._sterilize(raw) == expected, label)
        check(user._sterilize(raw) == system._sterilize(raw), f"both servers agree: {label}")

    flood = "".join(f"[{'#' * (i % 40):<40}] {i}%\r" for i in range(5000)) + "ready\x1b[K\n"
    rendered = user._sterilize(flood)
    check(rendered == "ready\n", "5000 carriage-return redraws collapse to the final line")
    check(len(flood) > 200 * len(rendered), "the collapse is the difference between 235 KB and a line")

    repeated = "retry\n" * 1000 + "done\n"
    rendered = user._sterilize(repeated)
    check(
        rendered == "retry\n[jarvis-shell] previous line repeated 999 more times\ndone\n",
        "1000 identical lines fold into one line plus a count",
    )

    # An unterminated OSC has no terminator to wait for; without a bound the
    # renderer would swallow the rest of the log looking for one.
    rendered = user._sterilize("\x1b]0;" + "A" * 5000 + "\nreal output\n")
    check(rendered.endswith("real output\n"), "an unterminated escape cannot swallow the log")

    # A cursor-forward names a column; materializing that column as padding is
    # how a dozen bytes of output become hundreds of megabytes. Every other hop
    # in this chain is bounded, and the transcript cap is applied AFTER
    # rendering, so it cannot be the thing that saves this one.
    cap = user._RENDER_MAX_COLS
    bomb = user._sterilize("\x1b[200000000Cx\n")
    check(len(bomb) <= cap + 2, "a runaway cursor-forward cannot pad past the margin")
    check(bomb.endswith("x\n"), "the character the cursor moved toward is still rendered")
    check(bomb == system._sterilize("\x1b[200000000Cx\n"), "both servers bound it the same way")
    check(
        user._sterilize("\x1b[200000000Gx\n") == bomb,
        "column-absolute is bounded like cursor-forward",
    )

    # Only motion into cells nobody wrote is bounded. A long line of real
    # output is the command's own evidence and is never cut.
    long_line = "z" * (cap * 3)
    check(
        user._sterilize(long_line + "\x1b[0m\n") == long_line + "\n",
        "a line of real output longer than the margin survives whole",
    )
    check(
        user._sterilize(long_line + "\x1b[1G!\n") == "!" + long_line[1:] + "\n",
        "a redraw still lands on a line longer than the margin",
    )

    # The same renderer feeds the live stream, where the padding would evict
    # every other line from the 64 KiB ring a dispatch REMIND tail reads —
    # destroying exactly the prompt visibility the live stream exists for.
    sink = io.StringIO()
    user._LiveStream(sink).feed(b"\x1b[5000000Cx")
    check(len(sink.getvalue()) <= cap + 1, "the live stream is bounded by the same margin")

    # The renderer feeds the live stream too, where a chunk boundary lands
    # wherever the reader stopped — inside an escape, or between CR and LF.
    for _label, raw, expected in STERILIZE_CASES:
        renderer = user._TerminalLines()
        completed = []
        pending = ""
        for ch in raw:
            done, pending = renderer.feed(ch)
            completed.extend(done)
        piecemeal = "".join(line + "\n" for line in user._collapse_repeats(completed)) + pending
        check(piecemeal == expected, f"one character at a time renders the same: {_label}")

    windows = [
        ((None, None), (0, "0123456789")),
        ((None, 3), (7, "789")),
        ((2, None), (2, "23456789")),
        ((2, 3), (2, "234")),
        ((99, 3), (10, "")),
        ((None, 99), (0, "0123456789")),
        ((None, 0), (10, "")),
    ]
    for (offset, tail), expected in windows:
        got = user._output_window("0123456789", offset, tail)
        check(got == expected, f"_output_window(offset={offset}, tail={tail}) == {expected}")
    check(user._output_window("", None, 5) == (0, ""), "a window over empty output clamps to empty")

    for name in (
        "_STERILIZE_TAG",
        "_LOG_REPEAT_RUN_MIN",
        "_TRANSCRIPT_MAX_CHARS",
        "_ESC_MAX_LEN",
        "_ESC_INTERMEDIATES",
        "_RENDER_MAX_COLS",
    ):
        check(
            getattr(user, name) == getattr(system, name),
            f"both servers share the same {name}",
        )
    check(
        isinstance(user._TRANSCRIPT_MAX_CHARS, int) and user._TRANSCRIPT_MAX_CHARS > 0,
        "the transcript cap is a positive number of characters",
    )
    check(
        isinstance(user._RENDER_MAX_COLS, int) and 0 < user._RENDER_MAX_COLS < user._TRANSCRIPT_MAX_CHARS,
        "the margin is positive and a fraction of the transcript cap",
    )


# ---------------------------------------------------------------------------
# 9b: the real server — sterilized transcript, byte-exact log, tail/offset
# ---------------------------------------------------------------------------

# Written to a file and run, rather than squeezed through `sh -c`: the point is
# the exact bytes reaching the PTY, and quoting them twice invites a typo that
# would silently weaken the test.
NOISY_SCRIPT = r"""
import sys
w = sys.stdout.write
w('\x1b]0;build\x07')
for i in range(0, 101, 10):
    w('downloading pkg [%3d%%]\r' % i)
w('\rdone\x1b[K\n')
w('fetching big-file.tar\rgot\n')
w('\x1b[1;32mOK\x1b[0m\n')
for _ in range(50):
    w('retrying...\n')
w('finished\a\n')
sys.stdout.flush()
"""

BULK_SCRIPT = r"""
import sys
for i in range(4000):
    sys.stdout.write('line %05d padding padding padding\n' % i)
sys.stdout.flush()
"""

# The bytes a terminfo-driven program puts on a real PTY, written literally so
# the test does not depend on ncurses being installed: `\x1b(B\x1b[m` is what
# `infocmp xterm-256color` gives for sgr0, and `\x1b(0` starts the line drawing
# a dialog/whiptail box is made of. run_job inherits TERM into a real PTY, so
# these are the conditions that produce them. The job ends on an unanswered
# prompt — the one line the tool description tells the model to read back.
TERMCAP_SCRIPT = r"""
import sys
w = sys.stdout.write
w('\x1b(B\x1b[mBuilding...\n')
w('\x1b(0lqqk\x1b(B\n')
w('\x1b[200000000Cx\n')
w('\x1b(B\x1b[mContinue? [Y/n] ')
sys.stdout.flush()
"""


def write_script(root, name, body):
    path = pathlib.Path(root) / name
    path.write_text(body)
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(path))}"


def sterilize_job_tests(env, root):
    print("  sterilized_transcript")
    srv = Server(env)
    srv.initialize()
    command = write_script(root, "noisy.py", NOISY_SCRIPT)
    is_err, payload = srv.call(1, "run_job", {"command": command, "job": "noisy"}, timeout=60)
    transcript = payload.get("transcript", "")
    check(not is_err and payload.get("exit_code") == 0, "the noisy job ran to completion")
    check("\x1b" not in transcript, "no escape sequence survives into the transcript")
    check("\x07" not in transcript, "no BEL survives into the transcript")
    check("\r" not in transcript, "no carriage return survives into the transcript")
    check("done\n" in transcript, "the cleared progress line renders as its final state")
    check("[ 50%]" not in transcript, "no intermediate progress frame is kept")
    check(
        "gotching big-file.tar\n" in transcript,
        "an UNCLEARED short redraw leaves the tail of the line under it",
    )
    check("OK\n" in transcript, "the colour-wrapped line keeps its text")
    check(transcript.count("retrying...") == 1, "the repeated line appears once")
    check(
        "previous line repeated 49 more times" in transcript,
        "the repeat count says how many were folded",
    )
    check(transcript.rstrip("\n").endswith("finished"), "the last line is intact")

    # Sterilization is a READ-time rendering: the log on disk is the evidence
    # and must still hold every byte the command wrote.
    raw = (pathlib.Path(root) / "jarvis-shell" / "noisy" / "out.log").read_bytes()
    check(b"\x1b]0;build\x07" in raw, "out.log still holds the raw OSC sequence")
    check(b"\x1b[1;32m" in raw, "out.log still holds the raw colour escape")
    check(raw.count(b"\r") > 10, "out.log still holds every carriage return")
    check(raw.count(b"retrying...") == 50, "out.log still holds all 50 repeated lines")
    check(len(raw) > 2 * len(transcript), "the transcript is a fraction of the raw log")

    print("  read_output_window")
    is_err, whole = srv.call(2, "read_output", {"job": "noisy"})
    total = whole.get("total_length")
    check(not is_err and whole.get("output") == transcript, "a whole read matches the transcript")
    check(whole.get("output_offset") == 0, "a whole read starts at offset 0")
    check(whole.get("output_length") == total, "a whole read returns every character")

    is_err, tail = srv.call(3, "read_output", {"job": "noisy", "tail": 20})
    check(not is_err and tail.get("output") == transcript[-20:], "tail returns the LAST characters")
    check(tail.get("output_offset") == total - 20, "tail reports where the window starts")
    check(tail.get("total_length") == total, "tail still reports the full length")

    is_err, clamped = srv.call(4, "read_output", {"job": "noisy", "tail": total * 10})
    check(not is_err and clamped.get("output") == transcript, "an oversized tail clamps to the whole output")

    is_err, offset = srv.call(5, "read_output", {"job": "noisy", "offset": 10})
    check(not is_err and offset.get("output") == transcript[10:], "offset alone reads through to the end")

    is_err, window = srv.call(6, "read_output", {"job": "noisy", "offset": 10, "tail": 25})
    check(not is_err and window.get("output") == transcript[10:35], "offset + tail is a window of that size")
    check(window.get("output_offset") == 10, "the window reports its own start")

    is_err, past = srv.call(7, "read_output", {"job": "noisy", "offset": total * 10})
    check(not is_err and past.get("output") == "", "an offset past the end clamps to empty")
    check(past.get("output_offset") == total, "a clamped offset reports the end")

    is_err, zero = srv.call(8, "read_output", {"job": "noisy", "tail": 0})
    check(not is_err and zero.get("output") == "", "tail 0 returns nothing and is not an error")

    for bad, label in (("12", "a string"), (-5, "a negative"), (1.5, "a fraction"), (True, "a bool")):
        is_err, payload = srv.call(9, "read_output", {"job": "noisy", "tail": bad})
        check(is_err, f"{label} tail is refused")
        check("tail" in payload.get("error", ""), f"{label} tail error names the argument")
    srv.close()

    print("  transcript_cap")
    srv = Server(env)
    srv.initialize()
    cap = load_server_module(USER_SERVER, "shell_cap")._TRANSCRIPT_MAX_CHARS
    command = write_script(root, "bulk.py", BULK_SCRIPT)
    is_err, payload = srv.call(1, "run_job", {"command": command, "job": "bulk"}, timeout=120)
    transcript = payload.get("transcript", "")
    check(not is_err and payload.get("exit_code") == 0, "the bulk job ran to completion")
    check("TRANSCRIPT TRUNCATED" in transcript, "an over-cap transcript carries a truncation marker")
    check(transcript.startswith("[jarvis-shell] TRANSCRIPT TRUNCATED"), "the marker is the first thing read")
    check("read_output" in transcript, "the marker names the tool that fetches the rest")
    check('"offset"' in transcript, "the marker names the argument that fetches the rest")

    is_err, whole = srv.call(2, "read_output", {"job": "bulk"})
    full = whole.get("output", "")
    check(not is_err and len(full) > cap, "the whole output is still readable through read_output")
    check(transcript.endswith(full[-cap:]), "the transcript kept the LAST cap characters")
    check(
        len(transcript) - len(full[-cap:]) == len(transcript) - cap,
        "nothing beyond the marker is added to the capped tail",
    )
    check(str(len(full)) in transcript, "the marker says how many characters there were")

    omitted = len(full) - cap
    is_err, head = srv.call(3, "read_output", {"job": "bulk", "offset": 0, "tail": cap})
    check(not is_err and head.get("output") == full[:cap], "the marker's recipe fetches the omitted head")
    check(str(omitted) in transcript, "the marker says how many characters were omitted")
    srv.close()

    print("  terminal_escapes")
    srv = Server(env)
    srv.initialize()
    margin = load_server_module(USER_SERVER, "shell_margin")._RENDER_MAX_COLS
    command = write_script(root, "termcap.py", TERMCAP_SCRIPT)
    is_err, payload = srv.call(1, "run_job", {"command": command, "job": "termcap"}, timeout=60)
    transcript = payload.get("transcript", "")
    check(not is_err and payload.get("exit_code") == 0, "the terminfo-noise job ran to completion")
    check("\x1b" not in transcript, "no escape sequence survives into the transcript")
    check(
        transcript.endswith("Continue? [Y/n] "),
        "the prompt line the model must echo back is verbatim",
    )
    check("BContinue" not in transcript, "sgr0's final byte is not welded onto the prompt")
    check(transcript.startswith("Building..."), "nor onto the first line")
    check("0lqqk" not in transcript, "a charset designation leaves no stray byte on its line")
    longest = max(len(line) for line in transcript.split("\n"))
    check(longest <= margin + 1, "a column no terminal has cannot stretch a line past the margin")
    check(len(transcript) < 4 * margin, "the whole transcript stays a few lines long")

    raw = (pathlib.Path(root) / "jarvis-shell" / "termcap" / "out.log").read_bytes()
    check(b"\x1b(B" in raw, "out.log still holds the raw charset designation")
    check(b"\x1b[200000000C" in raw, "out.log still holds the raw cursor-forward")
    srv.close()


# ---------------------------------------------------------------------------
# 9c: the live stderr stream is sterilized too
# ---------------------------------------------------------------------------

LIVE_SCRIPT = r"""
import sys, time
w = sys.stdout.write
for i in range(2000):
    w('\x1b[1;36m[%-40s]\x1b[0m %d%%\r' % ('#' * (i % 40), i % 101))
    if i % 500 == 0:
        sys.stdout.flush()
        time.sleep(0.15)
sys.stdout.flush()
w('\ndownload complete\n')
sys.stdout.flush()
answer = input('Proceed with install? [Y/n] ')
print('answered ' + answer.strip())
"""


def live_stream_tests(env, root):
    print("  live_stream_sterilized")
    first = Server(env)
    first.initialize()
    command = write_script(root, "live.py", LIVE_SCRIPT)
    first.send_call(2, "run_job", {"command": command, "job": "flood"})

    seen = wait_until(
        lambda: b"Proceed with install? [Y/n]" in bytes(first.stderr_buf), timeout=60
    )
    check(seen, "the prompt reaches the live stream despite the flood ahead of it")
    check(2 not in first.responses, "run_job is still blocked on the prompt")
    streamed = first.stderr_text()
    check("\x1b" not in streamed, "no escape sequence reaches the live stream")
    check("download complete" in streamed, "ordinary lines still stream through verbatim")

    second = Server(env)
    second.initialize()
    is_err, _payload = second.call(1, "send_input", {"job": "flood", "text": "Y\n"})
    check(not is_err, "the flooded job still answers send_input")
    second.close()

    msg = first.wait(2, timeout=60)
    payload = json.loads(msg["result"]["content"][0]["text"])
    check(payload.get("exit_code") == 0, "the flooded job exits cleanly once answered")
    check("answered Y" in payload.get("transcript", ""), "the answer took effect")

    raw = (pathlib.Path(root) / "jarvis-shell" / "flood" / "out.log").read_bytes()
    streamed = first.stderr_text()
    check(len(streamed) * 4 < len(raw), "the live stream is a small fraction of the raw log")
    check(
        streamed.count("Proceed with install?") == 1,
        "the prompt is not re-sent on every poll",
    )
    first.close()


# ---------------------------------------------------------------------------
# 10: _jobs_root() falls back to /tmp/jarvis-shell-{euid} without XDG_RUNTIME_DIR
# ---------------------------------------------------------------------------

def no_xdg_tests():
    """Verify _jobs_root() uses the /tmp fallback when XDG_RUNTIME_DIR is absent.

    Issue #70: when an elevated process (pkexec/sudo) inherits XDG_RUNTIME_DIR,
    geteuid() mismatches the dir's uid and _jobs_root() must fall back to
    /tmp/jarvis-shell-{euid}/. This test covers the simpler shape of that path:
    XDG_RUNTIME_DIR entirely absent — same fallback branch, no privilege dance needed.
    """
    print("  no_xdg_fallback")
    euid = os.geteuid()
    tmp_root = pathlib.Path(tempfile.gettempdir()) / f"jarvis-shell-{euid}"

    # Strip XDG_RUNTIME_DIR from the environment the servers inherit.
    no_xdg_env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}

    try:
        # 1. Quick-exit job: verify it lands in the /tmp fallback root.
        srv = Server(no_xdg_env)
        srv.initialize()
        is_err, payload = srv.call(1, "run_job", {"command": "echo hello", "job": "noxdg-echo"}, timeout=30)
        check(not is_err, "run_job works without XDG_RUNTIME_DIR")
        check(payload.get("exit_code") == 0, "the fallback-path job exits cleanly")
        check("hello" in payload.get("transcript", ""), "transcript carries the output")
        check((tmp_root / "noxdg-echo").is_dir(), f"job dir created under /tmp fallback ({tmp_root})")
        srv.close()

        # 2. Interactive job: a second separate-process server must resolve the same
        #    /tmp/jarvis-shell-{euid}/ path for send_input and read_output.
        prompt_cmd = (
            shlex.quote(sys.executable)
            + """ -c 'x = input("noxdg: "); print("got " + x)'"""
        )
        first = Server(no_xdg_env)
        first.initialize()
        first.send_call(2, "run_job", {"command": prompt_cmd, "job": "noxdg-prompt"})

        seen = wait_until(lambda: b"noxdg: " in bytes(first.stderr_buf), timeout=30)
        check(seen, "fallback-path job prompt reaches the live stream")
        check(2 not in first.responses, "run_job is still blocked on the fallback-path job")

        second = Server(no_xdg_env)
        second.initialize()
        is_err, _ = second.call(1, "send_input", {"job": "noxdg-prompt", "text": "hi\n"})
        check(not is_err, "send_input from a separate process finds the fallback-path job")

        is_err, out = second.call(2, "read_output", {"job": "noxdg-prompt"})
        check(not is_err, "read_output finds the fallback-path job")
        second.close()

        msg = first.wait(2, timeout=30)
        run_payload = json.loads(msg["result"]["content"][0]["text"])
        check(run_payload.get("exit_code") == 0, "fallback-path interactive job exits cleanly")
        check("got hi" in run_payload.get("transcript", ""), "transcript carries the answered output")
        first.close()

        # 3. kill_job: verify it resolves the same fallback path.
        first3 = Server(no_xdg_env)
        first3.initialize()
        first3.send_call(3, "run_job", {"command": "sleep 300", "job": "noxdg-kill"})
        child_pid_file = tmp_root / "noxdg-kill" / "child.pid"
        check(wait_until(child_pid_file.exists, timeout=15), "kill-target job dir appears in the /tmp fallback root")

        killer = Server(no_xdg_env)
        killer.initialize()
        is_err, _ = killer.call(1, "kill_job", {"job": "noxdg-kill"})
        check(not is_err, "kill_job from a separate process finds the fallback-path job")
        killer.close()
        first3.wait(3, timeout=15)
        first3.close()

    finally:
        # Kill any stray holders and remove only the noxdg-* job dirs we created.
        if tmp_root.is_dir():
            for job_dir in tmp_root.iterdir():
                if not job_dir.name.startswith("noxdg-"):
                    continue
                for pid_file in ("child.pid", "holder.pid"):
                    try:
                        pid = int((job_dir / pid_file).read_text())
                        os.killpg(pid, signal.SIGKILL)
                    except (OSError, ValueError):
                        pass
                shutil.rmtree(str(job_dir), ignore_errors=True)
            try:
                tmp_root.rmdir()  # succeeds only if now empty; leaves it alone otherwise
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 10: sudo in a job asks through the host's askpass program
# ---------------------------------------------------------------------------

def sudo_askpass_tests(env, root):
    print("  sudo_askpass")
    work = pathlib.Path(tempfile.mkdtemp(prefix="jarvis-shell-sudo-", dir=root))
    fakebin = work / "fakebin"
    fakebin.mkdir()
    fake_sudo = fakebin / "sudo"
    fake_sudo.write_text('#!/bin/sh\necho "fake sudo:" "$@"\n')
    fake_sudo.chmod(0o700)
    askpass = work / "askpass"
    # Never meant to run; if a real sudo ever did, this ends it rather than
    # hand it an empty password (a failed try for pam_faillock).
    askpass.write_text("#!/bin/sh\nkill -KILL $PPID\n")
    askpass.chmod(0o700)
    not_runnable = work / "askpass-not-runnable"
    not_runnable.write_text("#!/bin/sh\n")
    not_runnable.chmod(0o600)

    base = dict(env)
    base["PATH"] = f"{fakebin}{os.pathsep}{env.get('PATH', '')}"
    if shutil.which("sudo", path=base["PATH"]) != str(fake_sudo):
        check(False, "the stand-in sudo is first on PATH (refusing to go near a real sudo)")
        return

    def sudo_line(job, askpass_value):
        run_env = dict(base)
        run_env.pop("SUDO_ASKPASS", None)
        if askpass_value is not None:
            run_env["SUDO_ASKPASS"] = askpass_value
        srv = Server(run_env)
        srv.initialize()
        is_err, payload = srv.call(1, "run_job", {"command": "sudo echo hi", "job": job})
        srv.close()
        lines = [
            line for line in payload.get("transcript", "").splitlines()
            if line.startswith("fake sudo:")
        ]
        return (not is_err), (lines[0] if lines else "")

    as_root = os.geteuid() == 0
    ok, line = sudo_line("sudo-askpass", str(askpass))
    check(ok, "a job calling sudo runs with SUDO_ASKPASS set")
    if as_root:
        check(line == "fake sudo: echo hi", "as root, sudo in a job is left alone")
    else:
        check(line == "fake sudo: -A echo hi", "with SUDO_ASKPASS, sudo in a job runs with -A")
    ok, line = sudo_line("sudo-plain", None)
    check(ok and line == "fake sudo: echo hi", "without SUDO_ASKPASS, sudo in a job is left alone")
    ok, line = sudo_line("sudo-unrunnable", str(not_runnable))
    check(
        ok and line == "fake sudo: echo hi",
        "an askpass that cannot run leaves sudo alone (it would fail every sudo)",
    )
    ok, line = sudo_line("sudo-missing", str(work / "no-such-askpass"))
    check(ok and line == "fake sudo: echo hi", "a missing askpass leaves sudo alone")

    if sys.platform != "linux":
        return
    print("  job_ancestry")
    walk = (
        "import os\n"
        "pid, seen = os.getpid(), []\n"
        "while pid > 1 and len(seen) < 64:\n"
        "    stat = open(f'/proc/{pid}/stat').read()\n"
        "    pid = int(stat.rpartition(')')[2].split()[1])\n"
        "    seen.append(pid)\n"
        "print('ANCESTORS', ' '.join(map(str, seen)))\n"
    )
    srv = Server(env)
    srv.initialize()
    is_err, payload = srv.call(
        1,
        "run_job",
        {"command": f"{shlex.quote(sys.executable)} -c {shlex.quote(walk)}", "job": "ancestry"},
    )
    server_pid = srv.proc.pid
    srv.close()
    ancestors = []
    for line in payload.get("transcript", "").splitlines():
        if line.startswith("ANCESTORS "):
            ancestors = [int(p) for p in line.split()[1:]]
    check(not is_err and bool(ancestors), "the job printed its ancestry")
    check(
        server_pid in ancestors,
        "while run_job runs, the job descends from the server process that started it",
    )


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 11: what a call starts ends with the call
# ---------------------------------------------------------------------------

def _trap_script(mark, pidfile):
    """sh that records its pid, says it got Ctrl+C, and otherwise waits."""
    return (
        f"echo $$ > {shlex.quote(str(pidfile))}; "
        f"trap 'echo got-int > {shlex.quote(str(mark))}; exit 130' INT; "
        "while :; do sleep 0.2; done"
    )


def _group_gone(pgid):
    """No live process left in the group. A killed member whose parent died
    first stays a zombie until PID 1 reaps it, which on the PR runner can
    be never (2027-01-01); killpg(pgid, 0) still counts it."""
    proc = pathlib.Path("/proc")
    if not proc.is_dir():
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False
    for stat in proc.glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        # After the command's name: state, ppid, pgrp.
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] != "Z":
            return False
    return True


def _kill_group(pgid):
    if pgid is None:
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _read_pid(path):
    try:
        return int(pathlib.Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def call_gone_tests(env, root):
    print("  call_gone")
    work = pathlib.Path(root) / "call-gone"
    work.mkdir()
    jobs = pathlib.Path(root) / "jarvis-shell"

    def end(server, how):
        if how == "hang-up":
            server.proc.stdin.close()
        elif how == "SIGTERM":
            server.proc.send_signal(signal.SIGTERM)
        else:
            server.proc.kill()

    for how in ("hang-up", "SIGTERM", "SIGKILL"):
        job = f"gone-{how.lower()}"
        mark = work / f"{job}.int"
        server = Server(env)
        pgid = None
        try:
            server.initialize()
            server.send_call(1, "run_job", {"command": _trap_script(mark, work / f"{job}.pid"), "job": job})
            child_pid = jobs / job / "child.pid"
            check(wait_until(child_pid.exists), f"run_job started ({how})")
            pgid = _read_pid(child_pid)
            end(server, how)
            check(wait_until(lambda: server.proc.poll() is not None, timeout=5),
                  f"the server exits once its call went away ({how})")
            check(wait_until(mark.exists, timeout=10),
                  f"the job got Ctrl+C when its call went away ({how})")
            check(pgid is not None and wait_until(lambda: _group_gone(pgid), timeout=10),
                  f"the job's process group is gone ({how})")
            check(wait_until((jobs / job / "status").exists, timeout=5),
                  f"the job's holder recorded its end ({how})")
            log = (jobs / job / "out.log").read_text(errors="replace")
            check("went away" in log, f"the job's log says why it was stopped ({how})")
        finally:
            server.proc.kill()
            _kill_group(pgid)

    for tool in ("execute_command", "execute_script"):
        for how in ("hang-up", "SIGKILL"):
            name = f"{tool}-{how.lower()}"
            mark = work / f"{name}.int"
            pidfile = work / f"{name}.pid"
            script = _trap_script(mark, pidfile)
            if tool == "execute_command":
                arguments = {"command": "sh", "args": ["-c", script]}
            else:
                arguments = {"script": script}
            server = Server(env)
            pgid = None
            try:
                server.initialize()
                server.send_call(1, tool, arguments)
                check(wait_until(lambda: _read_pid(pidfile) is not None), f"{tool} started ({how})")
                pgid = _read_pid(pidfile)
                end(server, how)
                check(wait_until(lambda: server.proc.poll() is not None, timeout=5),
                      f"the server exits once its {tool} call went away ({how})")
                check(wait_until(mark.exists, timeout=10),
                      f"the {tool} command got Ctrl+C when its call went away ({how})")
                check(pgid is not None and wait_until(lambda: _group_gone(pgid), timeout=10),
                      f"the {tool} command's process group is gone ({how})")
            finally:
                server.proc.kill()
                _kill_group(pgid)
                if pgid is not None:
                    # Where a command shares the server's group, it leads none.
                    try:
                        os.kill(pgid, signal.SIGKILL)
                    except OSError:
                        pass

    print("  call_ended_normally")
    server = Server(env)
    server.initialize()
    is_err, payload = server.call(1, "run_job", {"command": "echo done", "job": "normal-end"})
    check(not is_err and payload.get("exit_code") == 0, "a job that ends on its own returns normally")
    bg = work / "background.pid"
    is_err, payload = server.call(
        2, "execute_command",
        {"command": "sh", "args": ["-c", f"sleep 30 > /dev/null 2>&1 & echo $! > {shlex.quote(str(bg))}"]},
    )
    check(not is_err, "an execute_command that ends on its own returns normally")
    server.close()
    time.sleep(1.5)
    log = (jobs / "normal-end" / "out.log").read_text(errors="replace")
    check("went away" not in log, "a job whose call answered gets no stop note")
    bg_pid = _read_pid(bg)
    alive = bg_pid is not None
    if alive:
        try:
            os.kill(bg_pid, 0)
        except OSError:
            alive = False
    check(alive, "a command's background child outlives a call that ended normally")
    if bg_pid is not None:
        try:
            os.kill(bg_pid, signal.SIGKILL)
        except OSError:
            pass

    print("  stop_escalates")
    mod = load_server_module(USER_SERVER, "jarvis_shell_stop_stages")
    if not hasattr(mod, "_stop_group"):
        check(False, "the server has a staged stop (_stop_group)")
        return
    mod._STOP_STAGES = ((signal.SIGINT, 0.5), (signal.SIGTERM, 0.5), (signal.SIGKILL, 0.0))
    for ignored, expected in (("INT", "SIGTERM"), ("INT TERM", "SIGKILL")):
        proc = subprocess.Popen(
            ["sh", "-c", f"trap '' {ignored}; while :; do sleep 0.1; done"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            time.sleep(0.3)
            started = time.monotonic()
            mod._stop_group(proc.pid)
            took = time.monotonic() - started
            code = proc.wait(timeout=5)
            # sh is reaped at once; its `sleep` child, killed with it, leaves
            # the group a moment later (CI, 2027-01-01).
            check(
                wait_until(lambda: _group_gone(proc.pid), timeout=5),
                f"a command ignoring {ignored} is stopped all the same",
            )
            check(code == -getattr(signal, expected), f"a command ignoring {ignored} ends by {expected}")
            check(took >= 0.4, f"{expected} came only after the earlier grace ({took:.2f}s)")
        finally:
            _kill_group(proc.pid)


def cleanup_jobs(root):
    """Best-effort teardown of any holder a failed test left running."""
    jobs_root = pathlib.Path(root) / "jarvis-shell"
    if not jobs_root.is_dir():
        return
    for job_dir in jobs_root.iterdir():
        for pid_file in ("child.pid", "holder.pid"):
            try:
                pid = int((job_dir / pid_file).read_text())
                os.killpg(pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass


def main():
    if sys.platform not in ("linux", "darwin"):
        print("SKIP: the job model self-test needs a Unix host (PTY + AF_UNIX).")
        return 0

    root = tempfile.mkdtemp(prefix="jarvis-shell-selftest-")
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = root
    # A host's askpass (run from inside JARVIS, say) would change what sudo
    # does in every job here; section 10 sets it where it means to.
    env.pop("SUDO_ASKPASS", None)
    try:
        interactive_tests(env, root)
        enter_tests(env)
        exit_code_tests(env)
        kill_tests(env, root)
        validation_tests(env)
        sweep_tests(env, root)
        crashed_holder_tests(env, root)
        spawn_timeout_tests(root)
        identity_tests(env)
        manifest_blocking_tests()
        sterilize_unit_tests()
        sterilize_job_tests(env, root)
        live_stream_tests(env, root)
        no_xdg_tests()
        sudo_askpass_tests(env, root)
        call_gone_tests(env, root)
    finally:
        cleanup_jobs(root)
        shutil.rmtree(root, ignore_errors=True)

    if FAILURES:
        print(f"\nFAIL: {len(FAILURES)} job-model self-test assertion(s) failed.")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("\nOK: job-model self-test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
