#!/usr/bin/env python3
"""selftest_needs_input.py — prove the shell servers' needs_input report fires.

Issue #63: after #62 gave shell commands a closed stdin, a command that expects
interactive input no longer hangs — it aborts, silently does nothing, or takes a
default. Any of those looks like an ordinary run to the LLM. The shell servers
now add a `needs_input` object to `execute_command`'s result when the tail of the
combined output still holds an unanswered prompt, so the model can surface it and
re-run non-interactively. This report is never a dialogue: no send_input, no PTY,
no held process.

This self-test has two halves:

  1. Unit-tests the pure helper `_detect_unanswered_prompt(tail)` against each
     prompt shape, a password prompt (which must get the distinct credential
     hint), a prompt shape buried MID-output (must NOT match), and clean output
     (must NOT match). Both servers' helpers are exercised and required to agree,
     since they are identical by design.

  2. Drives BOTH real servers over JSON-RPC — spawns `python3 server.py`, sends
     `initialize` then a `tools/call` for `execute_command` running each of the
     three real tool styles via `sh -c ...` — and asserts `needs_input` is
     present with the right shape while `success`/`exit_code` are untouched. A
     clean run whose output merely mentions "[Y/n]" mid-stream must carry no
     `needs_input`.

Offline, stdlib only.

Usage:
  python3 scripts/selftest_needs_input.py
"""
import importlib.util
import json
import os
import pathlib
import pwd
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
USER_SERVER = REPO / "servers" / "jarvis-shell" / "server.py"
SYSTEM_SERVER = REPO / "servers" / "jarvis-shell-system" / "server.py"

FAILURES = []


def check(condition, description):
    print(f"    {'ok  ' if condition else 'FAIL'}  {description}")
    if not condition:
        FAILURES.append(description)


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Half 1: the pure helper
# ---------------------------------------------------------------------------

MIDDLE_OUTPUT = (
    "Do you want to continue? [Y/n]\n"
    "Get:1 http://archive.example.org stable/main amd64 foo 1.2 [4 kB]\n"
    "Selecting previously unselected package foo:amd64 (yes/no) placeholder\n"
    "Unpacking foo (1.2) ...\n"
    "Setting up foo (1.2) ...\n"
    "Processing triggers ...\n"
    "Done.\n"
)

CLEAN_OUTPUT = "Reading state information...\nInstallation complete.\nTotal: 5 files.\n"


def unit_tests():
    print("  helper_unit_tests")
    user = load_module(USER_SERVER, "shell_user")
    system = load_module(SYSTEM_SERVER, "shell_system")
    detect = user._detect_unanswered_prompt

    confirm_cases = [
        ("[Y/n]", "Do you want to continue? [Y/n]"),
        ("[y/N]", "Overwrite '/etc/config'? [y/N]"),
        ("[Y/n/q]", "Install these 3 packages? [Y/n/q]"),
        ("(yes/no)", "Are you sure you want to proceed? (yes/no)"),
        ("trailing ?", "rm: remove regular file 'notes.txt'?"),
        ("trailing '? '", "Continue? "),
    ]
    for label, text in confirm_cases:
        result = detect(text)
        check(result is not None, f"{label!r} is detected as a prompt")
        if result is not None:
            check(result.get("prompted") is True, f"{label!r} sets prompted:true")
            check(result.get("prompt") == text.strip(), f"{label!r} prompt is the trimmed line")
            hint = result.get("hint", "")
            check("non-interactive" in hint, f"{label!r} gets the non-interactive hint")
            check("password" not in hint.lower(), f"{label!r} does NOT get the credential hint")

    # Password / passphrase prompts get a DISTINCT hint that forbids a blind
    # re-run — the credential boundary needs a human.
    password_cases = [
        "[sudo] password for user:",
        "Password:",
        "Enter passphrase for key '/home/u/.ssh/id_ed25519':",
    ]
    normal_hint = detect("Continue? [Y/n]")["hint"]
    for text in password_cases:
        result = detect(text)
        check(result is not None, f"password prompt {text!r} is detected")
        if result is not None:
            check(result.get("prompted") is True, f"password {text!r} sets prompted:true")
            check(result.get("prompt") == text.strip(), f"password {text!r} prompt is the trimmed line")
            hint = result.get("hint", "")
            check(hint != normal_hint, f"password {text!r} gets a DISTINCT hint")
            check("Do NOT re-run" in hint, f"password {text!r} hint forbids a blind re-run")
            check("credential" in hint, f"password {text!r} hint names the credential boundary")

    # Must NOT match.
    check(detect(MIDDLE_OUTPUT) is None, "a prompt shape MID-output does not match")
    check(detect(CLEAN_OUTPUT) is None, "clean output does not match")
    check(detect("") is None, "empty output does not match")
    check(detect("\n\n  \n") is None, "whitespace-only output does not match")

    # Both servers ship the same helper — require identical behavior on every
    # fixture above, so the two files cannot silently drift.
    for text in [t for _, t in confirm_cases] + password_cases + [MIDDLE_OUTPUT, CLEAN_OUTPUT, ""]:
        check(
            user._detect_unanswered_prompt(text) == system._detect_unanswered_prompt(text),
            f"both servers' helpers agree on {text[:32]!r}",
        )


    # #123: a timeout never cuts a package transaction off mid-hook.
    for mod in (user, system):
        ts = mod._timeout_seconds
        check(ts({"timeout": 30, "command": "sleep", "args": ["60"]}) == 30.0,
              "a timeout still applies to an ordinary command")
        check(ts({"timeout": 300, "script": "pacman -Syu --noconfirm"}) is None,
              "no timeout on a script running pacman")
        check(ts({"timeout": 300, "command": "/usr/bin/apt-get", "args": ["upgrade"]}) is None,
              "no timeout on a command running apt-get")
        check(ts({"timeout": 300, "command": "sh", "args": ["-c", "yay -S foo"]}) is None,
              "no timeout on a package manager inside sh -c")
        check(ts({"timeout": 30, "command": "grep", "args": ["pacman.conf", "x"]}) == 30.0,
              "a file named after one is not a package manager")
        check(ts({"command": "pacman"}) is None, "no timeout given, none applied")


# ---------------------------------------------------------------------------
# Half 2: the real servers over JSON-RPC
# ---------------------------------------------------------------------------

def rpc(server_path, calls, env=None):
    """Spawn `python3 server.py`, send initialize + the calls, collect results."""
    requests = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}]
    for i, (name, arguments) in enumerate(calls, start=1):
        requests.append(
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
    proc = subprocess.Popen(
        [sys.executable, str(server_path)],
        cwd=str(pathlib.Path(server_path).parent),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    stdin_blob = "".join(json.dumps(r) + "\n" for r in requests)
    out, _err = proc.communicate(stdin_blob, timeout=30)
    responses = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        responses[msg.get("id")] = msg
    # Map each call id -> the inner execute_command payload dict.
    payloads = []
    for i in range(1, len(calls) + 1):
        result = responses[i]["result"]
        payloads.append(json.loads(result["content"][0]["text"]))
    return payloads


def sh(script):
    return ("execute_command", {"command": "sh", "args": ["-c", script]})


# The three real tool styles, plus a password prompt and a clean run whose
# output merely mentions "[Y/n]" mid-stream.
JSONRPC_CASES = [
    # label, sh script, expected exit_code, expected success, needs_input?, prompt substr, credential hint?
    (
        "read-abort (exit 1, prompt in stderr)",
        "printf 'Overwrite /etc/config? [y/N] ' >&2; read ans || exit 1; echo changed",
        1, False, True, "[y/N]", False,
    ),
    (
        "rm -i (exit 0, did nothing, prompt in stderr)",
        "printf \"rm: remove regular file 'notes.txt'? \" >&2; read ans || true",
        0, True, True, "?", False,
    ),
    (
        "[Y/n] default-yes (exit 0, proceeded, prompt in stdout)",
        "echo 'Reading package lists... Done'; printf 'Do you want to continue? [Y/n] '",
        0, True, True, "[Y/n]", False,
    ),
    (
        "password prompt (exit 1, credential boundary)",
        "printf '[sudo] password for user: ' >&2; read ans || exit 1; echo authenticated",
        1, False, True, "password", True,
    ),
    (
        "clean run mentioning [Y/n] mid-output (no prompt)",
        "echo 'Selecting package foo [Y/n]-dev'; echo 'Unpacking foo ...'; echo 'Done.'",
        0, True, False, None, False,
    ),
]


def jsonrpc_tests():
    for server_path, tag in ((USER_SERVER, "jarvis-shell"), (SYSTEM_SERVER, "jarvis-shell-system")):
        print(f"  jsonrpc[{tag}]")
        payloads = rpc(server_path, [sh(script) for _, script, *_ in JSONRPC_CASES])
        for (label, _script, exit_code, success, wants_ni, prompt_substr, credential), payload in zip(
            JSONRPC_CASES, payloads
        ):
            check(payload["exit_code"] == exit_code, f"{label}: exit_code is {exit_code} (unchanged by detection)")
            check(payload["success"] is success, f"{label}: success is {success} (unchanged by detection)")
            if wants_ni:
                ni = payload.get("needs_input")
                check(isinstance(ni, dict), f"{label}: needs_input is present")
                if isinstance(ni, dict):
                    check(ni.get("prompted") is True, f"{label}: needs_input.prompted is true")
                    check(prompt_substr in ni.get("prompt", ""), f"{label}: prompt holds {prompt_substr!r}")
                    check(bool(ni.get("hint")), f"{label}: needs_input.hint is non-empty")
                    is_credential = "credential" in ni.get("hint", "")
                    check(is_credential == credential, f"{label}: credential hint == {credential}")
            else:
                check("needs_input" not in payload, f"{label}: needs_input is absent")


def tilde_tests():
    """execute_command has no shell, so it expands a leading ~ itself.

    The model writes `find ~ -name x` the way it would in a terminal; without a
    shell the "~" reached find as a literal directory name and failed. Only a
    leading "~" or "~/" is expanded, and the description must say that globs,
    pipes, redirects and $VARS are not interpreted.
    """
    with tempfile.TemporaryDirectory() as home:
        tool = pathlib.Path(home, "hello.sh")
        tool.write_text("#!/bin/sh\necho hello-from-home\n")
        tool.chmod(0o755)
        env = dict(os.environ, HOME=home)
        args = ["%s\n", "~", "~/x", "a~b", "~nosuchuser/x", "2>/dev/null"]
        calls = [
            ("execute_command", {"command": "printf", "args": args}),
            ("execute_command", {"command": "~/hello.sh"}),
        ]
        expected = [home, f"{home}/x", "a~b", "~nosuchuser/x", "2>/dev/null"]
        servers = ((USER_SERVER, "jarvis-shell"), (SYSTEM_SERVER, "jarvis-shell-system"))
        for server_path, tag in servers:
            print(f"  tilde[{tag}]")
            listed, ran = rpc(server_path, calls, env=env)
            check(
                listed["stdout"].splitlines() == expected,
                "a leading ~ or ~/ in args is expanded; "
                "other tildes and shell syntax stay literal",
            )
            check(
                ran["stdout"].strip() == "hello-from-home",
                "a leading ~/ in the command is expanded",
            )
            tools = load_module(server_path, f"desc_{tag}").TOOLS
            description = next(
                t["description"] for t in tools if t["name"] == "execute_command"
            )
            check(
                "without a shell" in description,
                "execute_command description says it runs without a shell",
            )
            check(
                "execute_script" in description,
                "execute_command description points to execute_script",
            )
            check(
                "root's, not the user's" in description,
                "execute_command description says whose home ~ is as root",
            )
            # As root HOME is the invoking user's (dmcp's root half restores
            # it), so ~ is root's own passwd home: `mkdir -p ~/.config/x` as
            # root must not leave root's files in the user's home.
            module = load_module(server_path, f"root_{tag}")
            real_geteuid, real_env = os.geteuid, dict(os.environ)
            os.geteuid, os.environ["HOME"] = (lambda: 0), home
            try:
                as_root = [module._expand_home(w) for w in ("~", "~/x", "a~b")]
            finally:
                os.geteuid = real_geteuid
                os.environ.clear()
                os.environ.update(real_env)
            root_home = pwd.getpwuid(0).pw_dir.rstrip("/") or "/"
            check(
                as_root == [root_home, os.path.join(root_home, "x"), "a~b"],
                "as root a leading ~ is root's home, not HOME",
            )


def cwd_tests():
    """A missing cwd is named as such, not reported as "Command not found".

    subprocess raises the same FileNotFoundError for a missing cwd as for a
    missing program, so `ls` with cwd=/home/user came back as exit 127
    "Command not found: ls" and the model could not tell what to fix. A
    leading ~ in cwd is expanded like one in the command and args.
    """
    with tempfile.TemporaryDirectory() as home:
        missing = os.path.join(home, "no-such-dir")
        env = dict(os.environ, HOME=home)
        calls = [
            ("execute_command", {"command": "ls", "cwd": missing}),
            ("execute_script", {"script": "ls", "cwd": missing}),
            ("execute_command", {"command": "pwd", "cwd": "~"}),
            ("execute_script", {"script": "pwd", "cwd": "~"}),
        ]
        servers = ((USER_SERVER, "jarvis-shell"), (SYSTEM_SERVER, "jarvis-shell-system"))
        for server_path, tag in servers:
            print(f"  cwd[{tag}]")
            *missed, cmd_home, scr_home = rpc(server_path, calls, env=env)
            for tool, payload in zip(("execute_command", "execute_script"), missed):
                check(
                    payload["success"] is False and payload["exit_code"] != 127,
                    f"{tool}: a missing cwd fails without exit 127",
                )
                check(
                    payload["stderr"] == f"Working directory not found: {missing}",
                    f"{tool}: a missing cwd is named in the error",
                )
            check(
                cmd_home["stdout"].strip() == home and scr_home["stdout"].strip() == home,
                "a leading ~ in cwd is expanded for both tools",
            )


def no_shell_tests():
    """A call that reads like a shell line says why it did not run as one.

    Test D (2027-01-01): the model sent `ls -laS ~/Downloads | head -6` to
    execute_command nine ways, each failing with `ls: invalid option -- '6'`,
    and `echo test > ~/notes.txt` printed its text, exited 0 and wrote
    nothing. The call still runs as sent; the result carries a `note` naming
    what a shell would have read, and a whole command line sent as the
    program's name gets an error that says so.
    """
    with tempfile.TemporaryDirectory() as home:
        target = os.path.join(home, "notes.txt")
        env = dict(os.environ, HOME=home)
        line = "sleep 90; echo done and tell me when it's finished."
        calls = [
            ("execute_command", {"command": "ls", "args": ["-la", "~", "|", "head", "-2"]}),
            ("execute_command", {"command": "echo", "args": ["test", ">", target]}),
            ("execute_command", {"command": "ls", "args": [os.path.join(home, "*.txt")]}),
            ("execute_command", {"command": line}),
            ("execute_command", {"command": "echo '" + "x" * 300 + "' > notes.txt"}),
            ("execute_command", {"command": "find", "args": [home, "-maxdepth", "0", "-exec", "echo", "{}", ";"]}),
            ("execute_command", {"command": "echo", "args": ["plain", "words"]}),
            ("execute_command", {"command": "no-such-program-here"}),
        ]
        servers = ((USER_SERVER, "jarvis-shell"), (SYSTEM_SERVER, "jarvis-shell-system"))
        for server_path, tag in servers:
            print(f"  no_shell[{tag}]")
            piped, wrote, globbed, whole, long_line, find, plain, missing = rpc(
                server_path, calls, env=env
            )
            check(
                "'|' was passed to it as text" in piped.get("note", "")
                and "execute_script" in piped["note"],
                "a pipe in args is named in a note pointing to execute_script",
            )
            check(
                wrote["success"] is True
                and "'>'" in wrote.get("note", "")
                and not os.path.exists(target),
                "a redirect that wrote nothing is named even though the call succeeded",
            )
            check(
                "was not expanded" in globbed.get("note", ""),
                "a glob that matched nothing, in a failed call, is named",
            )
            check(
                whole["exit_code"] == 127
                and whole["stderr"].startswith("No program is named")
                and "execute_script" in whole["stderr"],
                "a whole command line as the program's name says so",
            )
            check(
                long_line["stderr"].startswith("No program is named")
                and len(long_line["stderr"]) < 400,
                "a command line too long for a file name says so, cut short",
            )
            check(
                find["success"] is True and "note" not in find,
                "find's -exec ... ; gets no note",
            )
            check("note" not in plain, "a plain call gets no note")
            check(
                missing["stderr"] == "Command not found: no-such-program-here",
                "a missing program is still reported as not found",
            )


# ---------------------------------------------------------------------------
# Half 3: the two files keep the shared bodies byte-identical
# ---------------------------------------------------------------------------

def extract_block(text, header):
    """Return the source of the top-level def whose signature starts with header."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(header))
    end = start + 1
    while end < len(lines) and (lines[end].startswith((" ", "\t")) or lines[end] == ""):
        end += 1
    # Trim trailing blank lines that belong to the separator, not the block.
    while end > start + 1 and lines[end - 1] == "":
        end -= 1
    return "\n".join(lines[start:end])


def identity_tests():
    print("  byte_identity")
    user_src = USER_SERVER.read_text()
    system_src = SYSTEM_SERVER.read_text()
    for header in (
        "def _detect_unanswered_prompt(",
        "def _expand_home(",
        "def _call_execute_command(",
        "def _call_execute_script(",
        "def _shell_syntax(",
        "def _no_shell_note(",
        "def _not_a_program(",
        "def _run_result(",
    ):
        u = extract_block(user_src, header)
        s = extract_block(system_src, header)
        check(u == s, f"{header[:-1]!r} body is byte-identical in both servers")


def main():
    unit_tests()
    jsonrpc_tests()
    tilde_tests()
    cwd_tests()
    no_shell_tests()
    identity_tests()
    if FAILURES:
        print(f"\nFAIL: {len(FAILURES)} needs_input self-test assertion(s) failed.")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("\nOK: needs_input self-test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
