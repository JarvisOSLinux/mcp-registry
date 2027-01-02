#!/usr/bin/env python3
"""
JARVIS Shell MCP Server

Minimal stdio MCP server that runs shell commands and returns structured output.
No whitelist — security gating is handled by JARVIS's confirmation layer.
Uses only Python stdlib; no external dependencies.

Interactive commands run as named jobs: run_job double-forks a detached PTY
holder whose handle (out.log / in.sock / status / pids) lives on the
filesystem under $XDG_RUNTIME_DIR/jarvis-shell/, because every tool call is a
fresh, short-lived server process and only the filesystem survives between
calls.

What a call starts ends with the call. When the call goes away before its
command ends (whoever started it was stopped or died), the command is
stopped: Ctrl+C, then SIGTERM, then SIGKILL. A job's watcher (_spawn_holder)
and a command's guardian (_guard) do it from processes of their own, so it
happens however this server goes, SIGKILL included.
"""

import codecs
import json
import os
import pwd
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

try:
    import pty
except ImportError:
    # Windows has no PTY; the job tools then report "unsupported" instead of
    # the whole server failing at import.
    pty = None

# Shapes an unanswered interactive prompt leaves at the very end of a command's
# output. Matched against the last line only (see _detect_unanswered_prompt), so
# a "[Y/n]" inside a package list printed mid-output is not read as a live
# prompt.
_CONFIRM_PROMPT_RE = re.compile(r"(\[[A-Za-z](?:/[A-Za-z])+\]|\(yes/no\))\s*$", re.IGNORECASE)
_QUESTION_PROMPT_RE = re.compile(r"\?\s*$")
_PASSWORD_PROMPT_RE = re.compile(r"(?:password|passphrase)[^\n]*:\s*$", re.IGNORECASE)

TOOLS = [
    {
        "name": "execute_command",
        "description": (
            "Execute a program and return its stdout, stderr, and exit code. "
            "Use for single commands: 'python3', 'git', 'ls', etc. It runs the "
            "program without a shell: globs (*), pipes (|), redirects (> or "
            "2>/dev/null), && and $VARS reach the program as literal text; only "
            "a leading ~ is expanded, to the home of the user this server runs "
            "as (root's, not the user's, in jarvis-shell-system). Use "
            "execute_script for anything that needs a shell. stdin is "
            "closed, so an interactive command cannot be answered here; when the "
            "output ends in an unanswered prompt the result carries a "
            "'needs_input' object (prompted / prompt / hint) — surface it to the "
            "user and re-run non-interactively, or for a password prompt let a "
            "human act."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Executable name or path (e.g. 'python3', '/usr/bin/git')",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Arguments to pass to the command",
                    "default": [],
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory (defaults to current directory)",
                },
                "timeout": {
                    "type": "number",
                    "description": "Optional. Seconds before the command is killed. Omit to run with no timeout — long-running work is tracked and controlled via dispatch's REMIND/wait/kill, not killed here.",
                },
                "env": {
                    "type": "object",
                    "description": "Extra environment variables to merge with the current environment",
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "execute_script",
        "description": (
            "Execute a multi-line shell script via /bin/sh and return its output. "
            "Use for pipelines, conditionals, or multi-step shell logic."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {
                    "type": "string",
                    "description": "Shell script content to execute",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory",
                },
                "timeout": {
                    "type": "number",
                    "description": "Optional. Seconds before the command is killed. Omit to run with no timeout — long-running work is tracked and controlled via dispatch's REMIND/wait/kill, not killed here.",
                },
            },
            "required": ["script"],
        },
    },
    {
        "name": "open_app",
        "description": (
            "Open a file, URL, or application with the desktop's default handler "
            "(xdg-open / open / start). Use to launch a GUI app or show something "
            "to the user — not to run a command and read its output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "File path, URL, or application name to open",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "run_job",
        "description": (
            "Run a command that may need interactive input. The command runs "
            "under a real PTY as a named job that survives across tool calls, "
            "and this call BLOCKS until the job exits — so dispatch run_job "
            "as a concurrent task, not inline, and ALWAYS give that task a "
            "remind_after (30s is the suggested interval). The call parks for "
            "as long as the command waits on input, so with no reminder "
            "nothing ever reports that a prompt is up. While blocked, "
            "everything the command prints is streamed live to this task's "
            "stderr. The intended loop: dispatch run_job as a task; when a "
            "REMIND or status tail shows the command waiting on input (a "
            "prompt, a menu, a [Y/n]), call send_input with exactly what the "
            "output asked for; never guess input the output did not ask for. "
            "Returns the transcript, exit code, and job name. The transcript "
            "is what a terminal would have shown — carriage-return redraws "
            "collapsed to their final state, colour and cursor escapes "
            "removed — and is capped at its tail, with a truncation marker "
            "naming the read_output call that fetches the omitted head. "
            "Prefer execute_command for anything non-interactive."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to run under /bin/sh -c in the job's PTY",
                },
                "job": {
                    "type": "string",
                    "description": (
                        "Job name (1-64 chars: letters, digits, '.', '_', '-'). "
                        "Addresses the job from send_input / read_output / kill_job."
                    ),
                },
                "timeout": {
                    "type": "number",
                    "description": "Optional. Seconds before the job is killed. Omit to run with no timeout — long-running work is tracked and controlled via dispatch's REMIND/wait/kill, not killed here.",
                },
            },
            "required": ["command", "job"],
        },
    },
    {
        "name": "send_input",
        "description": (
            "Deliver input to a running job started by run_job (call this "
            "from a separate task — the run_job call itself stays blocked). "
            "The text is typed into the job's terminal and Enter is pressed "
            "after it, as a person answers a prompt: send \"y\" for a [Y/n]. "
            "Set enter to false only for a key the program reads by itself, "
            "without Enter. "
            "Returns immediately with a delivery confirmation; the effect "
            "shows up in the job's output (read_output, or the blocked "
            "run_job's stderr stream). Send only what the job's output "
            "actually asked for — never guess input it did not ask for."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {
                    "type": "string",
                    "description": "Name of the running job to send input to",
                },
                "text": {
                    "type": "string",
                    "description": "What to type, e.g. \"y\". Enter follows unless enter is false; text that already ends in a newline gets no second one.",
                },
                "enter": {
                    "type": "boolean",
                    "description": "Press Enter after the text (default true). false sends the text alone, for a key a program reads without Enter.",
                },
            },
            "required": ["job", "text"],
        },
    },
    {
        "name": "read_output",
        "description": (
            "Read a job's output so far, with its running/exited state. Works "
            "mid-run and after exit: while the job runs it returns everything "
            "printed so far (use it to see the exact prompt before "
            "send_input); once the job has exited it also carries the exit "
            "code. The output is what a terminal would have shown — "
            "carriage-return redraws collapsed to their final state, colour "
            "and cursor escapes removed. Pass 'tail' to read only the last N "
            "characters, which is usually all you need: an unanswered prompt "
            "is the last thing in the output. The reply reports "
            "output_offset / output_length / total_length so a long log can "
            "be walked with 'offset'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {
                    "type": "string",
                    "description": "Name of the job to read",
                },
                "tail": {
                    "type": "integer",
                    "description": (
                        "Optional. How many characters to return. Without "
                        "'offset' these are the LAST characters of the "
                        "output — the usual case, since a prompt sits at the "
                        "end. Clamped to what exists."
                    ),
                },
                "offset": {
                    "type": "integer",
                    "description": (
                        "Optional. Character index to start reading from. "
                        "With 'tail' it starts a window that many characters "
                        "wide; on its own it reads from there to the end. "
                        "Clamped to what exists. Omit both to read the whole "
                        "output."
                    ),
                },
            },
            "required": ["job"],
        },
    },
    {
        "name": "kill_job",
        "description": (
            "Terminate a running job: SIGTERM to the job's whole process "
            "group, escalating to SIGKILL after a short grace, then a report "
            "of what happened. Use for a job that is stuck, looping, or no "
            "longer needed — killing it unblocks the pending run_job call, "
            "which returns the transcript so far."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {
                    "type": "string",
                    "description": "Name of the job to terminate",
                },
            },
            "required": ["job"],
        },
    },
]


def _run_result(
    success: bool,
    exit_code: int,
    stdout: str,
    stderr: str,
    needs_input: dict | None = None,
    note: str | None = None,
) -> dict:
    payload = {
        "success": success,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
    }
    # Purely additive: a detected prompt never flips success or exit_code.
    if needs_input is not None:
        payload["needs_input"] = needs_input
    if note is not None:
        payload["note"] = note
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, indent=2),
            }
        ],
        "isError": not success,
    }


def _detect_unanswered_prompt(tail_text: str) -> dict | None:
    """Report an interactive prompt the command was left blocked on, or None.

    `tail_text` is the tail (~last 200 bytes) of the finished command's combined
    stdout+stderr. Detection keys on the SHAPE of the last line — a [Y/n]-style
    confirmation, a bare '...?' question, or a password/passphrase request — and
    is independent of the exit code, so it catches a tool that aborted (exit 1),
    one that silently did nothing (exit 0), and one that took a default and
    proceeded (exit 0) alike. It only ever adds a report; it never decides
    success.
    """
    if not tail_text:
        return None
    stripped = tail_text.rstrip("\r\n")
    if not stripped:
        return None
    last_line = stripped.rsplit("\n", 1)[-1].strip()
    if not last_line:
        return None

    if _PASSWORD_PROMPT_RE.search(last_line):
        return {
            "prompted": True,
            "prompt": last_line,
            "hint": (
                "The command asked for a password or passphrase — the credential "
                "boundary. stdin is closed, so it received none. Do NOT re-run "
                "blindly: a human must supply the secret (or a non-interactive "
                "credential source must be configured) before this can succeed."
            ),
        }

    if _CONFIRM_PROMPT_RE.search(last_line) or _QUESTION_PROMPT_RE.search(last_line):
        return {
            "prompted": True,
            "prompt": last_line,
            "hint": (
                "The command asked for input; stdin is closed, so its default was "
                "used (or it aborted). Re-run with the tool's non-interactive "
                "flag (e.g. -y / --yes / --noconfirm) to choose explicitly."
            ),
        }

    return None


# A package transaction is never cut off on a clock: a timeout killed only
# /bin/sh, and pacman, orphaned, died at its next write, mid-hook (#123).
_PACKAGE_MANAGER = re.compile(
    r"(?<![\w.-])(?:pacman|yay|paru|pamac|apt|apt-get|aptitude|dnf|yum|zypper"
    r"|flatpak|snap)(?![\w.-])"
)


def _timeout_seconds(arguments: dict):
    """Seconds before the command is killed, or None for no timeout.

    Long-running commands are not killed here on a default timer: dispatch's
    REMIND/wait/kill keeps JARVIS informed and in control instead. A timeout is
    applied only when the caller explicitly sets a positive one, and never to
    a command that runs a package manager.
    """
    t = arguments.get("timeout")
    if not t:
        return None
    said = [arguments.get("command"), arguments.get("script")]
    said += arguments.get("args") or []
    if _PACKAGE_MANAGER.search(" ".join(str(s) for s in said if s)):
        return None
    return float(t)


def _home() -> str:
    """The home of the user this server runs as. As root (jarvis-shell-system)
    HOME is still the invoking user's, which dmcp's root half restores from
    SUDO_UID/PKEXEC_UID, and a ~ there would leave root's files in it."""
    if os.geteuid() == 0:
        return pwd.getpwuid(0).pw_dir
    return os.path.expanduser("~")


def _expand_home(word: str) -> str:
    """Expand a leading ~ or ~/ to _home(); no shell runs here."""
    if word == "~" or word.startswith("~/"):
        return (_home().rstrip("/") + word[1:]) or "/"
    return word


class _CallerGone(BaseException):
    """The call went away: dmcp hung up, or stopped this server with SIGTERM."""


def _on_sigterm(signum, frame):
    raise _CallerGone()


def _caller_gone() -> bool:
    """Whether dmcp has hung up on this server's stdin.

    Polled, never read, so a request waiting on the pipe stays for the main
    loop."""
    if not hasattr(select, "poll"):
        return False
    poller = select.poll()
    poller.register(sys.stdin.fileno(), 0)
    try:
        events = poller.poll(0)
    except OSError:
        return False
    return any(ev & (select.POLLHUP | select.POLLERR) for _fd, ev in events)


def _stop_group(pgid: int) -> None:
    """Ctrl+C, then SIGTERM, then SIGKILL to a process group, each given its grace."""
    for sig, grace in _STOP_STAGES:
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
        deadline = time.monotonic() + grace
        while _group_alive(pgid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not _group_alive(pgid):
            return


def _detach_from_server(keep: tuple) -> None:
    """Make a forked process its own: a new session, off the server's pipes.

    The server's stdout is the JSON-RPC wire, and any other end of a pipe it
    holds (another job's lifeline, a command's output) must not stay open
    here. SIGTERM is the server's call-gone signal, not this process's.
    """
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    try:
        open_fds = [int(name) for name in os.listdir("/proc/self/fd")]
    except OSError:
        open_fds = list(range(3, 256))
    for fd in open_fds:
        if fd > 2 and fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


def _guard(pgid: int) -> int:
    """Start a guardian that stops the process group unless told it ended.

    Returns the pipe end to tell it on (_ended). If this server goes first,
    however it goes, the guardian reads EOF instead and stops the group.
    """
    read_fd, write_fd = os.pipe()
    first = os.fork()
    if first == 0:
        try:
            _detach_from_server(keep=(read_fd,))
            if os.fork() == 0:
                try:
                    try:
                        said = os.read(read_fd, 1)
                    except OSError:
                        said = b""
                    if not said:
                        _stop_group(pgid)
                finally:
                    os._exit(0)
        finally:
            os._exit(0)
    os.close(read_fd)
    os.waitpid(first, 0)
    return write_fd


def _ended(said) -> None:
    """Tell a command's guardian the command ended while its call still ran."""
    if said is None:
        return
    try:
        os.write(said, b"1")
    except OSError:
        pass
    os.close(said)


def _run_command(argv: list, *, script=None, cwd=None, env=None, timeout=None) -> tuple:
    """Run a command to its end as subprocess.run does: (exit code, stdout, stderr).

    The command has a session of its own, so a stop or a timeout reaches what
    it started and nothing else. If the call goes away first, this server
    exits, nobody being left to answer, and the command's guardian stops it.
    """
    proc = subprocess.Popen(
        argv,
        # The server's own stdin IS the JSON-RPC channel from dmcp. Without
        # this, a command that reads stdin (e.g. `pacman -Syu` prompting
        # [Y/n]) inherits that pipe: it blocks forever waiting on input the
        # channel will never carry, and can even swallow a later request off
        # the wire. DEVNULL turns an interactive prompt into an immediate
        # EOF, so such a command aborts with a legible error instead of
        # hanging. Non-interactive invocation (`--noconfirm`, `-y`) is the
        # caller's job — TLA already confirmed the command upstream.
        stdin=subprocess.DEVNULL if script is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    said = _guard(proc.pid) if hasattr(os, "fork") else None
    try:
        result = _wait_for_command(proc, argv, script, timeout)
    except Exception:
        _ended(said)
        raise
    _ended(said)
    return result


def _wait_for_command(proc, argv: list, script, timeout) -> tuple:
    started = time.monotonic()
    while True:
        try:
            stdout, stderr = proc.communicate(input=script, timeout=0.2)
            return proc.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            script = None
        if _caller_gone():
            raise _CallerGone()
        if timeout is not None and time.monotonic() - started > timeout:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                proc.kill()
            proc.communicate()
            raise subprocess.TimeoutExpired(argv, timeout)


# What a shell would have read as syntax. ";" alone is left out: find's
# -exec ... ; needs it as a plain argument, which is what it gets here.
_SHELL_OPERATORS = {
    "|", "||", "&&", "&", ">", ">>", "<", "<<", "2>", "2>>", "&>", "2>&1", ">&2", "1>&2",
}
_REDIRECT_PREFIXES = (">", "2>", "&>")
_NOT_A_PROGRAM = set(" \t|&;<>()$`*?\"'")


def _shell_syntax(args: list) -> list:
    """The arguments a shell would have taken as syntax, not as text."""
    found = []
    for word in args:
        if (
            word in _SHELL_OPERATORS
            or word.startswith(_REDIRECT_PREFIXES)
            or (word.startswith("<") and word[1:2] in ("/", "~", "."))
            or (word.endswith(";") and word != ";")
            or "$(" in word
            or "`" in word
        ):
            found.append(word)
    return found


def _cut(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _no_shell_note(command: str, args: list, failed: bool) -> str | None:
    """Why a call that reads like a shell line did not run as one (Test D,
    2027-01-01: `ls -laS ~/Downloads | head -6` failed nine times in a row
    with `ls: invalid option -- '6'`, and `echo test > ~/notes.txt` printed
    its text, exited 0 and wrote nothing). Added to the result, like
    needs_input; the call itself runs as sent."""
    syntax = _shell_syntax(args)
    if syntax:
        shown = ", ".join(repr(w) for w in syntax[:4])
        were = "was" if len(syntax) == 1 else "were"
        return (
            f"execute_command runs {_cut(command)!r} without a shell, so {shown} "
            f"{were} passed to it as text, not read as shell syntax. Send a line "
            "with pipes, redirects, ';', '&&' or globs to execute_script as its "
            "script."
        )
    if failed:
        globbed = [w for w in args if any(c in w for c in "*?[") and not os.path.exists(w)]
        if globbed:
            return (
                f"execute_command runs no shell, so {_cut(globbed[0])!r} was not expanded. "
                "Send a line with globs to execute_script as its script."
            )
    return None


def _not_a_program(command: str) -> str | None:
    """The error for a whole command line sent as the program's name."""
    if not any(c in _NOT_A_PROGRAM for c in command.strip()):
        return None
    return (
        f"No program is named {_cut(command)!r}: execute_command takes one program in "
        "'command' and its arguments in 'args', and runs no shell. Send a "
        "command line (with ';', pipes, redirects, quotes or globs) to "
        "execute_script as its script."
    )


def _call_execute_command(arguments: dict) -> dict:
    command = _expand_home(arguments["command"])
    args = [_expand_home(str(a)) for a in arguments.get("args") or []]
    cwd = _expand_home(arguments.get("cwd") or "") or None
    # Checked here: a missing cwd raises the same FileNotFoundError as a missing
    # program, and would be reported as "Command not found".
    if cwd and not os.path.isdir(cwd):
        return _run_result(False, -1, "", f"Working directory not found: {cwd}")
    timeout = _timeout_seconds(arguments)
    extra_env = arguments.get("env") or {}

    env = os.environ.copy()
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env.update(extra_env)

    try:
        code, stdout, stderr = _run_command(
            [command] + args, cwd=cwd, env=env, timeout=timeout
        )
        # Inspect only the tail so a "[Y/n]" mentioned mid-output (a package
        # list, a changelog) does not read as a live prompt.
        needs_input = _detect_unanswered_prompt(
            ((stdout or "") + (stderr or ""))[-200:]
        )
        return _run_result(
            code == 0,
            code,
            stdout,
            stderr,
            needs_input,
            _no_shell_note(command, args, code != 0),
        )
    except FileNotFoundError:
        return _run_result(
            False, 127, "", _not_a_program(command) or f"Command not found: {command}"
        )
    except subprocess.TimeoutExpired:
        return _run_result(False, -1, "", f"Command timed out after {timeout}s")
    except OSError as exc:
        # A whole line as the program's name can be too long for one
        # ("[Errno 36] File name too long").
        return _run_result(False, -1, "", _not_a_program(command) or str(exc))
    except Exception as exc:
        return _run_result(False, -1, "", str(exc))


def _call_execute_script(arguments: dict) -> dict:
    script = arguments["script"]
    cwd = _expand_home(arguments.get("cwd") or "") or None
    if cwd and not os.path.isdir(cwd):
        return _run_result(False, -1, "", f"Working directory not found: {cwd}")
    timeout = _timeout_seconds(arguments)

    env = os.environ.copy()
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")

    try:
        code, stdout, stderr = _run_command(
            ["/bin/sh"], script=script, cwd=cwd, env=env, timeout=timeout
        )
        return _run_result(code == 0, code, stdout, stderr)
    except subprocess.TimeoutExpired:
        return _run_result(False, -1, "", f"Script timed out after {timeout}s")
    except Exception as exc:
        return _run_result(False, -1, "", str(exc))


def _display_env() -> dict:
    """Env with display vars set, detected from XDG_RUNTIME_DIR when missing.

    A server started by dmcp does not always inherit the desktop session's
    WAYLAND_DISPLAY, and without it the opener has no display to target.
    """
    env = os.environ.copy()
    if "WAYLAND_DISPLAY" not in env:
        xdg_runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        for candidate in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(xdg_runtime, candidate)):
                env["WAYLAND_DISPLAY"] = candidate
                env.setdefault("XDG_RUNTIME_DIR", xdg_runtime)
                break
    env.setdefault("DISPLAY", ":0")
    return env


def _open_command(target: str) -> str:
    """Per-OS command to open a file/URL/app (never elevated)."""
    if sys.platform == "darwin":
        return f"open {shlex.quote(target)}"
    if sys.platform == "win32":
        # `start` needs an explicit empty title argument or it misreads a
        # quoted target as the window title.
        return f'cmd /c start "" {shlex.quote(target)}'
    return f"xdg-open {shlex.quote(target)}"


def _call_open_app(arguments: dict) -> dict:
    target = arguments.get("target")
    if not isinstance(target, str) or not target.strip():
        return _run_result(False, -1, "", "open_app requires a non-empty 'target'")

    env = (
        os.environ.copy()
        if sys.platform in ("darwin", "win32")
        else _display_env()
    )

    try:
        proc = subprocess.run(
            _open_command(target),
            shell=True,
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
    except subprocess.TimeoutExpired:
        # The opener handed off to a GUI app that kept the pipes open; the
        # launch itself succeeded, so this is not a failure.
        return _run_result(True, 0, f"Launched: {target}", "")
    except Exception as exc:
        return _run_result(False, -1, "", str(exc))

    if proc.returncode != 0:
        return _run_result(False, proc.returncode, proc.stdout, proc.stderr)
    return _run_result(True, 0, f"Opened: {target}", proc.stderr)


# \Z, not $: $ also matches before a trailing newline, which would admit
# 'evil\n' as a job name — and '..\n' past the explicit dot-name check.
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
_JOB_LOG = "out.log"
_JOB_SOCK = "in.sock"
_JOB_STATUS = "status"
_JOB_HOLDER_PID = "holder.pid"
_JOB_CHILD_PID = "child.pid"
_JOB_BIN = "bin"
_JOB_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_JOB_FINISHED_TTL_SECS = 24 * 60 * 60
# Shields a job dir a concurrent run_job created moments ago, before its holder
# wrote holder.pid — without this the sweep would read "no pid, no status" as a
# crashed holder and delete a job that is still being born.
_JOB_SWEEP_GRACE_SECS = 60
_JOB_KILL_GRACE_SECS = 2.0
_JOB_HOLDER_READY_TIMEOUT_SECS = 10
# How a command is stopped once the call that started it has gone. Ctrl+C
# comes first and gets a minute: on SIGINT a package manager stops where it
# chooses and lets go of its lock, which SIGTERM and SIGKILL leave behind.
_STOP_STAGES = ((signal.SIGINT, 60.0), (signal.SIGTERM, 5.0), (signal.SIGKILL, 0.0))

# Sterilization (issue #69). out.log is written byte-exact and read
# rendered: under a PTY a progress bar redraws one line thousands of times and
# every redraw is bytes, so the raw log is the wrong thing to hand an LLM.
_STERILIZE_TAG = "[jarvis-shell]"
_ESC = "\x1b"
# Openers of an escape sequence that runs until a string terminator rather
# than a single final byte (OSC and friends).
_ESC_STRING_OPENERS = "]PX^_"
# A malformed or killed writer can leave such a sequence unterminated forever;
# without a bound the buffer would swallow the rest of the log.
_ESC_MAX_LEN = 4096
# Openers of an ECMA-48 nF sequence: ESC + intermediate byte(s) + one FINAL
# byte, so ESC and the opener alone are not the whole sequence. `ESC ( B` is
# terminfo's own sgr0 prefix for xterm/screen/tmux, which every `tput sgr0`
# and every ncurses program emits under a PTY, and `ESC ( 0` starts the line
# drawing dialog/whiptail box prompts are made of — reading either as two
# characters would leave its final byte behind as text, welded onto the front
# of whatever came next. That next thing is often the prompt line.
_ESC_INTERMEDIATES = "".join(chr(code) for code in range(0x20, 0x30))
# A terminal stops the cursor at its right margin. This renderer has no width,
# so an unbounded column lets `ESC[200000000C` — a dozen bytes a command chose
# to write — materialize hundreds of megabytes of padding, in memory, on the
# live stream, and again on every re-read. The transcript cap cannot save it:
# that is applied to text already rendered. Wider than any terminal a human
# reads, and only motion into cells nobody wrote is bounded — a long line of
# real output is never cut.
_RENDER_MAX_COLS = 1024
_NEEDS_RENDER_RE = re.compile("[\r\b\a\x00\x1b]")
# BEL is an audible alert and NUL is padding: neither is content.
_DROPPED_CONTROLS = "\a\x00"
_LOG_REPEAT_RUN_MIN = 3
_TRANSCRIPT_MAX_CHARS = 32768


def _jobs_unsupported() -> str | None:
    if pty is not None and sys.platform in ("linux", "darwin"):
        return None
    return (
        "Job tools need a Unix PTY and Unix sockets, which this host "
        f"({sys.platform}) does not provide; only Linux and macOS are "
        "supported. Use execute_command for non-interactive commands."
    )


def _jobs_root() -> str:
    euid = os.geteuid()
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.path.isdir(xdg):
        try:
            if os.stat(xdg).st_uid == euid:
                return os.path.join(xdg, "jarvis-shell")
        except OSError:
            pass
    return os.path.join(tempfile.gettempdir(), f"jarvis-shell-{euid}")


def _ensure_jobs_root() -> str:
    """Create (0700) and trust-check the per-user jobs directory.

    The /tmp fallback is a shared namespace, so a pre-planted directory owned
    by another uid would let a co-resident user read job output and feed input
    into jobs. Same caution as dmcp's broker socket dir: refuse anything not
    owned by us, refuse a non-directory (lstat also catches a symlink), and
    tighten a pre-existing looser mode.
    """
    root = _jobs_root()
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(root)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"refusing to use {root}: not a directory")
    if st.st_uid != os.geteuid():
        raise RuntimeError(
            f"refusing to use {root}: owned by uid {st.st_uid}, not {os.geteuid()}"
        )
    os.chmod(root, 0o700)
    return root


def _job_file(job_dir: str, name: str) -> str:
    return os.path.join(job_dir, name)


def _read_int(path: str) -> int | None:
    try:
        with open(path, "r", encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_file(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # EPERM still means the pid exists.
        return True
    return True


def _job_state(job_dir: str) -> tuple:
    """One of ('exited', code), ('running', None), ('crashed', None).

    'crashed' means the holder died without recording an exit code — nothing
    will ever finish this job.
    """
    code = _read_int(_job_file(job_dir, _JOB_STATUS))
    if code is not None:
        return "exited", code
    holder = _read_int(_job_file(job_dir, _JOB_HOLDER_PID))
    if holder is not None and _pid_alive(holder):
        return "running", None
    return "crashed", None


def _read_job_log(job_dir: str) -> str:
    try:
        with open(_job_file(job_dir, _JOB_LOG), "rb") as f:
            return f.read().decode(errors="replace")
    except OSError:
        return ""


class _TerminalLines:
    """Render terminal output into the lines a terminal would have shown.

    out.log holds every byte the command wrote to its PTY, which is not what
    anyone saw: a pacman-style progress bar redraws one line thousands of
    times with carriage returns, each redraw carrying its own colour and
    cursor escapes. Replaying that spends a context window on frames of an
    animation nobody watched. Rendering keeps the FINAL visible state of each
    line instead — what a human at that terminal actually read.

    Incremental, because the same renderer feeds the live stream, where a
    chunk boundary falls wherever the reader happened to stop: mid escape
    sequence, or between the CR and the LF of a line ending. Everything that
    outlives a chunk lives in this object.

    A CR/LF pair needs no lookahead and so cannot be split wrongly: CR only
    moves the cursor and LF ends the line with whatever cells exist, so the
    pair renders as one plain line break however the two arrive.
    """

    def __init__(self) -> None:
        self._cells: list = []
        self._col = 0
        self._esc = ""

    def feed(self, text: str) -> tuple:
        """Consume text; return (completed lines, the line still being drawn)."""
        completed = []
        for ch in text:
            if self._esc:
                self._esc += ch
                self._end_escape()
            elif ch == _ESC:
                self._esc = ch
            elif ch == "\n":
                completed.append("".join(self._cells))
                self._cells = []
                self._col = 0
            elif ch == "\r":
                self._col = 0
            elif ch == "\b":
                self._col = max(0, self._col - 1)
            elif ch not in _DROPPED_CONTROLS:
                self._put(ch)
        return completed, "".join(self._cells)

    def _put(self, ch: str) -> None:
        # A tab occupies one cell rather than advancing to the next tab stop:
        # expanding it would rewrite the command's own output, and the only
        # cost of leaving it alone is column drift when a tab-indented line is
        # redrawn over.
        if self._col < len(self._cells):
            self._cells[self._col] = ch
        else:
            self._cells.extend(" " * (self._col - len(self._cells)))
            self._cells.append(ch)
        self._col += 1

    def _end_escape(self) -> None:
        """Close the buffered escape sequence once its terminator arrives."""
        seq = self._esc
        if len(seq) < 2:
            return
        kind = seq[1]
        if kind == "[":
            if len(seq) > 2 and "\x40" <= seq[-1] <= "\x7e":
                self._csi(seq[2:])
                self._esc = ""
            elif len(seq) > _ESC_MAX_LEN:
                self._esc = ""
        elif kind in _ESC_STRING_OPENERS:
            if seq.endswith("\a") or seq.endswith(_ESC + "\\") or len(seq) > _ESC_MAX_LEN:
                self._esc = ""
        elif kind in _ESC_INTERMEDIATES:
            if seq[-1] not in _ESC_INTERMEDIATES or len(seq) > _ESC_MAX_LEN:
                self._esc = ""
        else:
            self._esc = ""

    def _seek(self, col: int) -> None:
        """Move the cursor, stopping at a right margin the way a terminal does."""
        self._col = max(0, min(col, max(_RENDER_MAX_COLS, len(self._cells))))

    def _csi(self, body: str) -> None:
        """Apply a CSI sequence's effect on THIS line; drop everything else.

        Erase-in-line is what decides whether a redraw actually erased
        anything: a bare CR only moves the cursor, so a short redraw over a
        longer line leaves the old tail visible — which is what a terminal
        shows — and only an explicit erase wipes it. Horizontal cursor motion
        is the same arithmetic as a backspace. Colour, vertical motion and
        screen operations cannot change one line's text, and honouring them
        would mean keeping a whole screen buffer, so they are dropped.
        """
        final = body[-1]
        params = body[:-1]
        if params.startswith("?"):
            return
        head = params.split(";")[0]
        # isdecimal, not isdigit: isdigit admits '²' and friends, which
        # int() then refuses — and this parses bytes a command chose to write.
        value = int(head) if head.isdecimal() else None
        if final == "K":
            mode = value or 0
            if mode == 0:
                del self._cells[self._col:]
            elif mode == 1:
                blank = min(self._col + 1, len(self._cells))
                self._cells[:blank] = " " * blank
            elif mode == 2:
                self._cells = []
        elif final == "G":
            self._seek((value or 1) - 1)
        elif final == "D":
            self._seek(self._col - (value or 1))
        elif final == "C":
            self._seek(self._col + (value or 1))


def _render_lines(text: str) -> tuple:
    """Rendered lines of `text`, skipping the renderer when nothing needs it."""
    if not _NEEDS_RENDER_RE.search(text):
        # Ordinary command output is the overwhelming majority and renders to
        # itself; a multi-megabyte log should not pay for a per-character
        # Python loop that cannot change a single character of it.
        plain = text.split("\n")
        return plain[:-1], plain[-1]
    return _TerminalLines().feed(text)


def _collapse_repeats(lines: list) -> list:
    """Fold a run of identical lines into the line plus a count.

    A retry loop, a watchdog, or a spinner drawn without carriage returns
    emits the same line until something changes. The line is worth reading
    once; the repetition is worth a number, not a copy each.
    """
    folded = []
    index = 0
    while index < len(lines):
        line = lines[index]
        run = 1
        while index + run < len(lines) and lines[index + run] == line:
            run += 1
        folded.append(line)
        if run > _LOG_REPEAT_RUN_MIN:
            folded.append(f"{_STERILIZE_TAG} previous line repeated {run - 1} more times")
        else:
            folded.extend([line] * (run - 1))
        index += run
    return folded


def _sterilize(text: str) -> str:
    """What a terminal would have shown, with repeated lines collapsed.

    Applied at READ time only. out.log keeps the exact bytes the command
    wrote, so nothing here can destroy evidence: a later reader — or a
    human — can always go back to the file.

    The trailing line is never folded into a repeat count and never trimmed.
    An unanswered prompt has no newline after it, so it IS that line, and
    touching the tail could hide the very question the job model exists to
    surface.
    """
    lines, pending = _render_lines(text)
    rendered = _collapse_repeats(lines)
    return "".join(line + "\n" for line in rendered) + pending


def _output_window(text: str, offset, tail) -> tuple:
    """Slice `text` for read_output's 'offset'/'tail'; returns (start, chunk).

    'tail' is a window size and 'offset' its start; with no offset the window
    ends at the end of the output, which is the case that matters because an
    unanswered prompt is the last thing in it. Both clamp to what exists
    rather than erroring: a caller paging a log that is still growing should
    not have to learn its length first.
    """
    total = len(text)
    size = total if tail is None else max(0, min(tail, total))
    start = max(0, total - size) if offset is None else max(0, min(offset, total))
    return start, text[start:min(total, start + size)]


def _optional_count(arguments: dict, key: str) -> tuple:
    """Read an optional non-negative integer argument; returns (value, error)."""
    value = arguments.get(key)
    if value is None:
        return None, None
    # bool is an int in Python, and a `true` here is a caller mistaking this
    # for a flag — better to say so than to silently read it as 1.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        return None, f"read_output '{key}' must be a whole number of characters"
    if value < 0:
        return None, f"read_output '{key}' must not be negative"
    return int(value), None


def _job_transcript(job_dir: str, job: str) -> str:
    """run_job's transcript: sterilized, and capped at its tail.

    The end is the half worth keeping — the exit state, the error, the
    question left unanswered all live there — so the cap drops the head and
    says so where it cannot be missed. This was the last uncapped hop in the
    chain (dmcp retains 64 KiB of a child's stderr, dispatch's per-task ring
    is 64 KiB, a REMIND carries 4096 characters). The cap here is the
    tightest of the four because a transcript, unlike those, lands whole in
    the model's context as a tool result.
    """
    text = _sterilize(_read_job_log(job_dir))
    if len(text) <= _TRANSCRIPT_MAX_CHARS:
        return text
    start = len(text) - _TRANSCRIPT_MAX_CHARS
    return (
        f"{_STERILIZE_TAG} TRANSCRIPT TRUNCATED: this is the LAST "
        f"{_TRANSCRIPT_MAX_CHARS} of {len(text)} characters; the first {start} "
        f"are omitted. Read them with read_output "
        f'{{"job": "{job}", "offset": <n>, "tail": {_TRANSCRIPT_MAX_CHARS}}}, '
        f"walking <n> from 0 up to {start}.\n"
    ) + text[start:]


def _holder_relay(master_fd: int, listener, log_fd: int, child_pid: int) -> int:
    """Pump PTY output into out.log and socket input into the PTY until exit.

    The master is non-blocking and pending input is written only when select
    says the PTY is writable, so a full PTY buffer — or a reader that is gone —
    can never wedge the holder. After the child is reaped the loop keeps
    draining only while output keeps arriving: orphaned grandchildren may hold
    the slave open forever, and status is about the command actually run.
    """
    os.set_blocking(master_fd, False)
    conns = []
    pending = b""
    exit_code = None
    drain_deadline = None
    while True:
        rlist = [master_fd, listener] + conns
        wlist = [master_fd] if pending else []
        ready_r, ready_w, _ = select.select(rlist, wlist, [], 0.2)
        if master_fd in ready_r:
            try:
                chunk = os.read(master_fd, 65536)
            except BlockingIOError:
                chunk = None
            except OSError:
                # Linux reports a fully-closed slave as EIO, not EOF.
                chunk = b""
            if chunk:
                os.write(log_fd, chunk)
                if drain_deadline is not None:
                    drain_deadline = time.monotonic() + 0.5
            elif chunk == b"":
                break
        if listener in ready_r:
            try:
                conn, _addr = listener.accept()
                conn.setblocking(False)
                conns.append(conn)
            except OSError:
                pass
        for conn in list(conns):
            if conn not in ready_r:
                continue
            try:
                data = conn.recv(65536)
            except BlockingIOError:
                continue
            except OSError:
                data = b""
            if data:
                pending += data
            else:
                conns.remove(conn)
                conn.close()
        if pending and master_fd in ready_w:
            try:
                pending = pending[os.write(master_fd, pending):]
            except BlockingIOError:
                pass
            except OSError:
                pending = b""
        if exit_code is None:
            done_pid, wstatus = os.waitpid(child_pid, os.WNOHANG)
            if done_pid == child_pid:
                exit_code = os.waitstatus_to_exitcode(wstatus)
                drain_deadline = time.monotonic() + 0.5
        if drain_deadline is not None and time.monotonic() >= drain_deadline:
            break
    for conn in conns:
        conn.close()
    if exit_code is None:
        # EOF on the master with the child still unreaped: it is exiting (or
        # detached after closing every slave fd, in which case the job truly
        # has not finished yet and this holder must keep waiting for it).
        exit_code = os.waitstatus_to_exitcode(os.waitpid(child_pid, 0)[1])
    return exit_code


def _holder_main(job_dir: str, command: str, ready_fd: int) -> None:
    """Body of the detached holder process; never returns.

    Runs with stdin/stdout/stderr already on /dev/null: this process was
    forked from the server, whose stdout is the JSON-RPC wire — a single stray
    byte there would corrupt the protocol stream.
    """
    log_fd = os.open(
        _job_file(job_dir, _JOB_LOG), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
    )
    sock_path = _job_file(job_dir, _JOB_SOCK)
    exit_code = -1
    try:
        _write_file(_job_file(job_dir, _JOB_HOLDER_PID), str(os.getpid()))
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(sock_path)
        os.chmod(sock_path, 0o600)
        listener.listen(4)
        listener.setblocking(False)

        child_pid, master_fd = pty.fork()
        if child_pid == 0:
            env = os.environ.copy()
            env["PATH"] = env.get("PATH") or _JOB_DEFAULT_PATH
            bin_dir = _job_file(job_dir, _JOB_BIN)
            if os.path.isdir(bin_dir):
                env["PATH"] = bin_dir + os.pathsep + env["PATH"]
            try:
                os.execve("/bin/sh", ["/bin/sh", "-c", command], env)
            finally:
                os._exit(127)

        _write_file(_job_file(job_dir, _JOB_CHILD_PID), str(child_pid))
        os.write(ready_fd, b"1")
        os.close(ready_fd)
        exit_code = _holder_relay(master_fd, listener, log_fd, child_pid)
    except Exception as exc:
        try:
            os.write(log_fd, f"\n[jarvis-shell] job holder error: {exc!r}\n".encode())
        except OSError:
            pass
    finally:
        # status doubles as the "job finished" signal; write-then-rename so a
        # reader can never observe a half-written exit code.
        try:
            tmp_path = _job_file(job_dir, _JOB_STATUS + ".tmp")
            _write_file(tmp_path, str(exit_code))
            os.replace(tmp_path, _job_file(job_dir, _JOB_STATUS))
        except OSError:
            pass
        try:
            os.unlink(sock_path)
        except OSError:
            pass
        os._exit(0)


def _spawn_holder(job_dir: str, command: str) -> None:
    """Start a holder for the job via double fork + setsid.

    Every tool call is a fresh, short-lived server process (one-shot dmcp
    lifecycle), so the holder must outlive us — only the filesystem handle
    survives between calls. It runs in a session of its own, and the first
    fork stays as its parent until it ends instead of exiting at once: while
    this call runs, the job's processes are descendants of the process that
    started it, so a host can tell this job's `sudo` from anyone else's by
    walking /proc (see _write_sudo_askpass). The first fork also watches this
    server (_watch_the_call) and stops the job if the server goes first. The
    ready pipe makes startup synchronous: by the
    time the ready byte arrives, holder.pid, in.sock and child.pid all exist.
    A holder that dies during setup closes the pipe instead, and the caller's
    wait loop reports that as crashed (or exited -1, when the holder got far
    enough to record status). The one failure decided here is a holder that
    stays alive but never signals ready: it is killed and startup fails,
    because falling into the blocking read would hang run_job forever.
    """
    read_fd, write_fd = os.pipe()
    life_r, life_w = os.pipe()
    first = os.fork()
    if first == 0:
        try:
            # Off the server's pipes before lingering: dmcp reads them to EOF.
            _detach_from_server(keep=(write_fd, life_r))
            holder = os.fork()
            if holder == 0:
                os.close(life_r)
                _holder_main(job_dir, command, write_fd)
            # Only the holder may keep the ready pipe open, so its death
            # still reads as EOF.
            os.close(write_fd)
            _watch_the_call(job_dir, holder, life_r)
        finally:
            os._exit(0)
    os.close(write_fd)
    os.close(life_r)
    # life_w stays open until this server exits: that EOF is the watcher's cue.
    ready, _, _ = select.select([read_fd], [], [], _JOB_HOLDER_READY_TIMEOUT_SECS)
    if not ready:
        # A dead holder closes the pipe (readable EOF); only a wedged-but-alive
        # one times out, and the blocking read below would then wait on it
        # forever. Best-effort kill so it cannot wedge indefinitely off-record.
        os.close(read_fd)
        holder = _read_int(_job_file(job_dir, _JOB_HOLDER_PID))
        if holder is not None:
            try:
                os.kill(holder, signal.SIGKILL)
            except OSError:
                pass
        raise RuntimeError(
            "job holder did not become ready within "
            f"{_JOB_HOLDER_READY_TIMEOUT_SECS}s and was killed"
        )
    try:
        os.read(read_fd, 1)
    except OSError:
        pass
    os.close(read_fd)


def _watch_the_call(job_dir: str, holder: int, life_r: int) -> None:
    """Wait for the holder, and stop the job if the server that started it goes first.

    The server holds the pipe's write end until it exits, so EOF means the
    server is gone: it answered (the job has ended), or its call went away.
    """
    while True:
        ready, _, _ = select.select([life_r], [], [], 0.5)
        if os.waitpid(holder, os.WNOHANG)[0] == holder:
            return
        if ready:
            break
    # A server that answered did so after the holder recorded the exit, which
    # it does within half a second of the command ending.
    deadline = time.monotonic() + 1.0
    while _job_state(job_dir)[0] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    pgid = _read_int(_job_file(job_dir, _JOB_CHILD_PID))
    if _job_state(job_dir)[0] == "running" and pgid is not None:
        try:
            log_fd = os.open(_job_file(job_dir, _JOB_LOG), os.O_WRONLY | os.O_APPEND)
            os.write(
                log_fd,
                f"\n{_STERILIZE_TAG} The call that started this job went away; "
                "stopping it (Ctrl+C, then SIGTERM, then SIGKILL).\n".encode(),
            )
            os.close(log_fd)
        except OSError:
            pass
        _stop_group(pgid)
    os.waitpid(holder, 0)


def _write_sudo_askpass(job_dir: str) -> None:
    """Give the job a `sudo` that asks through the host's askpass program.

    sudo in a job reads its password from the job's terminal, where only the
    caller can type, and the caller is a model that must never hold one. When
    the host names an askpass program in SUDO_ASKPASS, the job's PATH starts
    with a `sudo` that runs the real one with -A: sudo then runs that program
    for the password, so the host asks the user and the password reaches sudo
    alone. Without SUDO_ASKPASS, as root, or where the job dir cannot hold a
    program, sudo asks on the terminal as before. sudo refuses -A with -S, so
    a password piped into `sudo -S` fails here.
    """
    askpass = os.environ.get("SUDO_ASKPASS", "")
    if os.geteuid() == 0 or not askpass or not os.access(askpass, os.X_OK):
        return
    real = shutil.which("sudo", path=os.environ.get("PATH") or _JOB_DEFAULT_PATH)
    if real is None:
        return
    bin_dir = _job_file(job_dir, _JOB_BIN)
    try:
        os.mkdir(bin_dir, 0o700)
        shim = os.path.join(bin_dir, "sudo")
        _write_file(shim, f'#!/bin/sh\nexec {shlex.quote(real)} -A "$@"\n')
        os.chmod(shim, 0o700)
        usable = os.access(shim, os.X_OK)
    except OSError:
        usable = False
    if not usable:
        # A noexec runtime dir: a sudo that cannot run is worse than none.
        shutil.rmtree(bin_dir, ignore_errors=True)


class _LiveStream:
    """Sterilize a job's output onto a sink as it arrives.

    dispatch surfaces a running task's stderr tail in REMIND/status signals,
    so this live copy is what lets the model see a prompt while run_job is
    still blocked. It gets the same treatment as the transcript for the same
    reason: a progress bar flooding this stream is the transcript problem one
    hop later, and the ring it lands in holds only 64 KiB.

    Redraws are coalesced per feed. The caller polls the log every 100ms, so
    however many times the command redrew a line in between, the sink sees at
    most one redraw of it — while text the sink already holds is never
    re-sent when a line merely grew, so ordinary output still streams out
    verbatim and promptly.
    """

    def __init__(self, sink) -> None:
        self._sink = sink
        # Incremental: a chunk boundary can fall inside a multi-byte
        # character, and decoding each chunk on its own would mangle it.
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._renderer = _TerminalLines()
        self._shown = ""

    def feed(self, chunk: bytes) -> None:
        completed, pending = self._renderer.feed(self._decoder.decode(chunk))
        parts = []
        for line in completed:
            parts.append(self._delta(line))
            parts.append("\n")
            self._shown = ""
        if pending != self._shown:
            parts.append(self._delta(pending))
            self._shown = pending
        self._write("".join(parts))

    def finish(self) -> None:
        """Terminate a trailing partial line so nothing is glued onto it."""
        if self._shown:
            self._write("\n")
            self._shown = ""

    def _delta(self, line: str) -> str:
        if not self._shown:
            return line
        if line.startswith(self._shown):
            return line[len(self._shown):]
        # The line was redrawn over text the sink already holds. A carriage
        # return says that in the terminal's own vocabulary and keeps the
        # newest state last, which is the part a tail actually reads.
        return "\r" + line

    def _write(self, text: str) -> None:
        if not text:
            return
        self._sink.write(text)
        self._sink.flush()


def _stream_job_output(log_path: str, offset: int, stream) -> int:
    """Feed new out.log bytes to `stream` — never stdout, the JSON-RPC wire.

    Read as raw bytes and decoded by the stream, which is the only thing that
    knows where the previous read stopped: a partial UTF-8 sequence at a
    chunk boundary must not be mangled.
    """
    try:
        with open(log_path, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except OSError:
        return offset
    if chunk:
        stream.feed(chunk)
    return offset + len(chunk)


def _job_name_error(job) -> str | None:
    """A job name is a path component under the jobs root, nothing more.

    The regex admits '.' and '..', which are path navigation rather than
    names — the explicit check is what keeps a job inside the root.
    """
    if isinstance(job, str) and _JOB_NAME_RE.match(job) and job not in (".", ".."):
        return None
    return (
        f"Invalid job name {job!r}: use 1-64 characters from letters, digits, "
        "'.', '_', '-' (it is used as a directory name; no slashes, no '.' or '..')"
    )


def _job_response(success: bool, payload: dict) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
        "isError": not success,
    }


def _job_error(message: str, job=None) -> dict:
    payload = {"success": False, "error": message}
    if job is not None:
        payload["job"] = job
    return _job_response(False, payload)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _terminate_job(job_dir: str) -> str:
    """SIGTERM the job's process group, escalating to SIGKILL after a grace.

    The group is the command child's own session (pty.fork calls setsid), so
    everything the command spawned goes with it — but not the holder, which
    must survive to reap the child and record the exit code.
    """
    pgid = _read_int(_job_file(job_dir, _JOB_CHILD_PID))
    if pgid is None:
        return "no recorded process group; nothing to signal"
    sent = []
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        except OSError as exc:
            return f"{sig.name} to process group {pgid} failed: {exc}"
        sent.append(sig.name)
        deadline = time.monotonic() + _JOB_KILL_GRACE_SECS
        while time.monotonic() < deadline and _group_alive(pgid):
            time.sleep(0.05)
        if not _group_alive(pgid):
            break
    if _group_alive(pgid):
        return f"sent {' then '.join(sent)}, but the process group is still alive"
    if sent:
        return f"process group terminated by {' then '.join(sent)}"
    return "process group was already gone"


def _release_crashed_job(job_dir: str) -> None:
    """Best-effort SIGTERM to a crashed job's process group, before removal.

    child.pid in this dir is the ONLY handle to the command's session — the
    holder that would have reaped and signalled it is dead. Removing the dir
    without signalling first would leave a still-running command as a runaway
    nothing can ever address again. Alive is checked first, and ESRCH/EPERM
    are swallowed: the group is already gone, or was never ours to signal —
    either way removal may proceed.
    """
    pgid = _read_int(_job_file(job_dir, _JOB_CHILD_PID))
    if pgid is None or not _group_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass


def _call_run_job(arguments: dict) -> dict:
    unsupported = _jobs_unsupported()
    if unsupported is not None:
        return _job_error(unsupported)
    command = arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        return _job_error("run_job requires a non-empty 'command' string")
    job = arguments.get("job")
    invalid = _job_name_error(job)
    if invalid is not None:
        return _job_error(invalid)
    timeout = _timeout_seconds(arguments)

    try:
        root = _ensure_jobs_root()
        job_dir = os.path.join(root, job)
        if os.path.isdir(job_dir):
            state, _code = _job_state(job_dir)
            if state == "running":
                return _job_error(
                    f"Job '{job}' already exists and is still running. Pick "
                    "another name, or use send_input / read_output / kill_job "
                    "to interact with the live job.",
                    job,
                )
            if state == "crashed":
                _release_crashed_job(job_dir)
            shutil.rmtree(job_dir, ignore_errors=True)
        os.mkdir(job_dir, 0o700)
        _write_sudo_askpass(job_dir)
        _spawn_holder(job_dir, command)
    except (OSError, RuntimeError) as exc:
        return _job_error(f"Could not start job '{job}': {exc}", job)

    log_path = _job_file(job_dir, _JOB_LOG)
    stream = _LiveStream(sys.stderr)
    sys.stderr.write(f"[job {job}] started: {command}\n")
    sys.stderr.flush()
    offset = 0
    started = time.monotonic()
    while True:
        offset = _stream_job_output(log_path, offset, stream)
        state, code = _job_state(job_dir)
        if state != "running":
            break
        if _caller_gone():
            # The job's watcher stops it once this server is gone.
            os._exit(1)
        if timeout is not None and time.monotonic() - started > timeout:
            _terminate_job(job_dir)
            state, code = "timeout", None
            break
        time.sleep(0.1)
    _stream_job_output(log_path, offset, stream)
    stream.finish()
    transcript = _job_transcript(job_dir, job)

    if state == "exited":
        return _job_response(
            code == 0,
            {"success": code == 0, "exit_code": code, "job": job, "transcript": transcript},
        )
    if state == "timeout":
        return _job_response(
            False,
            {
                "success": False,
                "exit_code": -1,
                "job": job,
                "transcript": transcript,
                "error": f"Job timed out after {timeout}s and was killed",
            },
        )
    return _job_response(
        False,
        {
            "success": False,
            "exit_code": -1,
            "job": job,
            "transcript": transcript,
            "error": "Job holder died without recording an exit code",
        },
    )


def _call_send_input(arguments: dict) -> dict:
    unsupported = _jobs_unsupported()
    if unsupported is not None:
        return _job_error(unsupported)
    job = arguments.get("job")
    invalid = _job_name_error(job)
    if invalid is not None:
        return _job_error(invalid)
    text = arguments.get("text")
    if not isinstance(text, str) or not text:
        return _job_error(
            "send_input requires a non-empty 'text' string (to press Enter "
            'alone, send "\\n")',
            job,
        )
    enter = arguments.get("enter", True)
    if not isinstance(enter, bool):
        return _job_error("send_input's 'enter' must be true or false", job)
    # A model answering "[Y/n]" sends "y" as a person would type it; the y
    # alone sat in pacman's line buffer until a second call sent Enter
    # (Project-JARVIS, 2026-12-05).
    if enter and not text.endswith(("\n", "\r")):
        text += "\n"
    try:
        root = _ensure_jobs_root()
    except (OSError, RuntimeError) as exc:
        return _job_error(str(exc), job)
    job_dir = os.path.join(root, job)
    if not os.path.isdir(job_dir):
        return _job_error(
            f"Unknown job '{job}' — no such job exists (run_job starts one)", job
        )
    state, code = _job_state(job_dir)
    if state == "exited":
        return _job_error(
            f"Job '{job}' already exited with code {code}; input not delivered", job
        )
    if state == "crashed":
        return _job_error(
            f"Job '{job}' holder died without recording an exit code; "
            "input not delivered",
            job,
        )
    payload = text.encode()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    try:
        client.connect(_job_file(job_dir, _JOB_SOCK))
        client.sendall(payload)
    except OSError as exc:
        return _job_error(
            f"Could not deliver input to job '{job}' ({exc}); it may have just exited",
            job,
        )
    finally:
        client.close()
    return _job_response(
        True,
        {
            "success": True,
            "job": job,
            "delivered_bytes": len(payload),
            "result": (
                "Typed into the job's terminal"
                + (
                    " and Enter pressed"
                    if text.endswith(("\n", "\r"))
                    else " without Enter"
                )
                + "; the effect shows up in the job's output (read_output, or "
                "the blocked run_job's stderr stream)"
            ),
        },
    )


def _call_read_output(arguments: dict) -> dict:
    unsupported = _jobs_unsupported()
    if unsupported is not None:
        return _job_error(unsupported)
    job = arguments.get("job")
    invalid = _job_name_error(job)
    if invalid is not None:
        return _job_error(invalid)
    tail, bad_tail = _optional_count(arguments, "tail")
    if bad_tail is not None:
        return _job_error(bad_tail, job)
    offset, bad_offset = _optional_count(arguments, "offset")
    if bad_offset is not None:
        return _job_error(bad_offset, job)
    try:
        root = _ensure_jobs_root()
    except (OSError, RuntimeError) as exc:
        return _job_error(str(exc), job)
    job_dir = os.path.join(root, job)
    if not os.path.isdir(job_dir):
        return _job_error(
            f"Unknown job '{job}' — no such job exists (run_job starts one)", job
        )
    state, code = _job_state(job_dir)
    text = _sterilize(_read_job_log(job_dir))
    start, chunk = _output_window(text, offset, tail)
    payload = {
        "success": True,
        "job": job,
        "state": state,
        "output": chunk,
        "output_offset": start,
        "output_length": len(chunk),
        "total_length": len(text),
    }
    if state == "exited":
        payload["exit_code"] = code
    elif state == "crashed":
        payload["note"] = "The job's holder died without recording an exit code"
    return _job_response(True, payload)


def _call_kill_job(arguments: dict) -> dict:
    unsupported = _jobs_unsupported()
    if unsupported is not None:
        return _job_error(unsupported)
    job = arguments.get("job")
    invalid = _job_name_error(job)
    if invalid is not None:
        return _job_error(invalid)
    try:
        root = _ensure_jobs_root()
    except (OSError, RuntimeError) as exc:
        return _job_error(str(exc), job)
    job_dir = os.path.join(root, job)
    if not os.path.isdir(job_dir):
        return _job_error(
            f"Unknown job '{job}' — no such job exists (run_job starts one)", job
        )
    state, code = _job_state(job_dir)
    if state == "exited":
        return _job_response(
            True,
            {
                "success": True,
                "job": job,
                "state": "exited",
                "exit_code": code,
                "result": f"Job already exited with code {code}; nothing to kill",
            },
        )
    result = _terminate_job(job_dir)
    # Give the holder a beat to reap the child and record the exit code the
    # kill provoked, so the caller sees "exited" rather than a stale "running".
    deadline = time.monotonic() + _JOB_KILL_GRACE_SECS
    while time.monotonic() < deadline:
        state, code = _job_state(job_dir)
        if state == "exited":
            break
        time.sleep(0.05)
    payload = {"success": True, "job": job, "state": state, "result": result}
    if state == "exited":
        payload["exit_code"] = code
    elif state == "crashed":
        payload["note"] = (
            "The job's holder was already dead, so no exit code was recorded; "
            "the process group was signalled directly"
        )
    return _job_response(True, payload)


def _sweep_stale_jobs() -> None:
    """Startup sweep of job dirs nothing will ever come back for.

    Two rules: a dir with no status whose holder is dead is a crashed holder's
    residue (nothing will ever finish it), and a finished dir older than 24h
    has had its day. _JOB_SWEEP_GRACE_SECS shields a dir a concurrent run_job
    created moments ago, before its holder wrote holder.pid. Passive on the
    root itself: a foreign-owned or replaced root is left alone, never created
    or repaired here.
    """
    if _jobs_unsupported() is not None:
        return
    root = _jobs_root()
    try:
        st = os.lstat(root)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        return
    now = time.time()
    for name in os.listdir(root):
        job_dir = os.path.join(root, name)
        if not os.path.isdir(job_dir):
            continue
        try:
            status_age = now - os.stat(_job_file(job_dir, _JOB_STATUS)).st_mtime
        except OSError:
            status_age = None
        if status_age is not None:
            if status_age > _JOB_FINISHED_TTL_SECS:
                shutil.rmtree(job_dir, ignore_errors=True)
            continue
        try:
            dir_age = now - os.stat(job_dir).st_mtime
        except OSError:
            continue
        if dir_age < _JOB_SWEEP_GRACE_SECS:
            continue
        holder = _read_int(_job_file(job_dir, _JOB_HOLDER_PID))
        if holder is not None and _pid_alive(holder):
            continue
        _release_crashed_job(job_dir)
        shutil.rmtree(job_dir, ignore_errors=True)


def _handle(request: dict) -> dict | None:
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params") or {}

    # Notifications have no id and require no response.
    if req_id is None:
        return None

    def ok(result: Any) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "jarvis-shell-mcp", "version": "1.1.0"},
        })

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "execute_command":
            return ok(_call_execute_command(arguments))
        if name == "execute_script":
            return ok(_call_execute_script(arguments))
        if name == "open_app":
            return ok(_call_open_app(arguments))
        if name == "run_job":
            return ok(_call_run_job(arguments))
        if name == "send_input":
            return ok(_call_send_input(arguments))
        if name == "read_output":
            return ok(_call_read_output(arguments))
        if name == "kill_job":
            return ok(_call_kill_job(arguments))
        return err(-32601, f"Unknown tool: {name}")

    return err(-32601, f"Method not found: {method}")


def main() -> None:
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        _serve()
    except _CallerGone:
        os._exit(1)


def _serve() -> None:
    try:
        _sweep_stale_jobs()
    except Exception:
        # A cleanup failure must never take down the JSON-RPC loop.
        pass
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
