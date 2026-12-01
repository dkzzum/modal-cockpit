from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from modal_cockpit.cli import confirm_or_fail, main
from modal_cockpit.core import ModalCockpit

from .conftest import read_toml


def base_args(tmp_path: Path) -> list[str]:
    return ["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml")]


def test_cli_add_list_current_switch_never_prints_secrets(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    assert main(args + ["add", "beta", "--token-id", "ak-beta", "--token-secret", "as-beta"]) == 0
    assert main(args + ["list"]) == 0
    assert main(args + ["switch", "beta"]) == 0
    assert main(args + ["current"]) == 0

    output = capsys.readouterr().out
    assert "as-alpha" not in output
    assert "as-beta" not in output
    assert "ak-alpha" not in output
    assert "ak-beta" not in output
    assert "active profile: beta" in output
    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["active"] is True


def test_cli_backup_and_restore_requires_yes(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    assert main(args + ["backup", "--reason", "cli test"]) == 0
    backup_line = [line for line in capsys.readouterr().out.splitlines() if line.startswith("backup: ")][-1]
    backup_id = backup_line.removeprefix("backup: ")

    assert main(args + ["restore", backup_id]) == 2
    assert main(args + ["restore", backup_id, "--yes"]) == 0


def test_cli_env_emits_only_profile_metadata(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    capsys.readouterr()
    assert main(args + ["env", "alpha"]) == 0
    output = capsys.readouterr().out
    assert "MODAL_PROFILE=alpha" in output
    assert "MODAL_CONFIG_PATH=" in output
    assert "unset MODAL_ENVIRONMENT" in output
    assert "unset MODAL_SERVER_URL" in output
    assert "ak-alpha" not in output
    assert "as-alpha" not in output


def test_cli_version(capsys):
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    output = capsys.readouterr().out
    assert output.startswith("modal-cockpit ")


def test_cli_transfer_requires_confirmation(tmp_path: Path):
    args = base_args(tmp_path)
    assert main(args + ["transfer", "alpha", "beta", "data"]) == 2


def test_cli_transfer_passes_options(tmp_path: Path, monkeypatch, capsys):
    captured = {}

    def fake_transfer(self, source, destination, volume, **kwargs):
        captured.update({"source": source, "destination": destination, "volume": volume, **kwargs})
        return {
            "source_volume": volume,
            "destination_volume": kwargs.get("destination_volume") or volume,
            "created_volume": True,
            "files": 2,
            "bytes": 12,
        }

    monkeypatch.setattr(ModalCockpit, "transfer_volume", fake_transfer)
    args = base_args(tmp_path)
    rc = main(
        args
        + [
            "transfer",
            "alpha",
            "beta",
            "data",
            "--dest-volume",
            "data-copy",
            "--force",
            "--yes",
            "--source-env",
            "main",
            "--dest-env",
            "backup",
        ]
    )

    assert rc == 0
    assert captured["source"] == "alpha"
    assert captured["destination"] == "beta"
    assert captured["volume"] == "data"
    assert captured["destination_volume"] == "data-copy"
    assert captured["force"] is True
    assert captured["source_environment"] == "main"
    assert captured["destination_environment"] == "backup"
    output = capsys.readouterr().out
    assert "transferred: data -> data-copy" in output
    assert "source volumes were not modified or deleted" in output


def test_confirmation_prompt_goes_to_stderr(monkeypatch, capsys):
    class TtyInput(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", TtyInput("yes\n"))

    confirm_or_fail("test action", False, "subject")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "test action" in captured.err


def test_exec_keep_env_after_alias_is_parsed(monkeypatch, tmp_path: Path):
    captured = {}

    def fake_exec(self, alias, command, *, keep_credential_env=False):
        captured.update(alias=alias, command=command, keep_credential_env=keep_credential_env)
        return 0

    monkeypatch.setattr(ModalCockpit, "exec", fake_exec)
    rc = main(base_args(tmp_path) + ["exec", "alpha", "--keep-env", "--", "modal", "app", "list"])

    assert rc == 0
    assert captured["keep_credential_env"] is True
    assert captured["command"] == ["modal", "app", "list"]


def test_doctor_json_is_machine_readable(tmp_path, capsys):
    import json as json_module

    from modal_cockpit.cli import main

    rc = main(["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml"), "doctor", "--json"])
    payload = json_module.loads(capsys.readouterr().out)
    assert rc == 0
    assert {"checks", "ok"} <= set(payload)
    assert all({"level", "name", "message"} <= set(item) for item in payload["checks"])


def _cli_env(tmp_path, **extra):
    import os as os_module

    env = {key: value for key, value in os_module.environ.items() if not key.startswith("MODAL_")}
    env.update(HOME=str(tmp_path / "home"), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    env.update(extra)
    return env


def _cli(tmp_path, *args):
    import sys as sys_module

    return [
        sys_module.executable, "-m", "modal_cockpit",
        "--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml"), *args,
    ]


def _seed_cli_account(tmp_path):
    import subprocess as subprocess_module

    (tmp_path / "home").mkdir(exist_ok=True)
    subprocess_module.run(
        _cli(tmp_path, "add", "alpha", "--token-id", "ak-alpha-secret", "--token-secret", "-", "--activate"),
        input="as-alpha-secret\n", text=True, env=_cli_env(tmp_path), check=True, capture_output=True,
    )


def test_exec_exit_codes_for_missing_and_non_executable_commands(tmp_path):
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    missing = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", "definitely-not-a-command-xyz"),
        env=_cli_env(tmp_path), capture_output=True, text=True, check=False,
    )
    script = tmp_path / "not-executable.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o644)
    denied = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", str(script)), env=_cli_env(tmp_path), capture_output=True, text=True, check=False
    )
    assert (missing.returncode, denied.returncode) == (127, 126)
    assert "Traceback" not in missing.stderr + denied.stderr


def _start_trapping_child(tmp_path, signum_name, exit_code):
    import subprocess as subprocess_module
    import sys as sys_module

    child = tmp_path / "child.py"
    child.write_text(
        "import signal, sys, time\n"
        f"signal.signal(signal.{signum_name}, lambda *a: sys.exit({exit_code}))\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    process = subprocess_module.Popen(
        _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, str(child)),
        env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, stderr=subprocess_module.PIPE, text=True,
        start_new_session=True,
    )
    assert process.stdout.readline().strip() == "ready"
    return process


def test_exec_ctrl_c_lets_child_shut_down_gracefully(tmp_path):
    import os as os_module
    import signal as signal_module

    _seed_cli_account(tmp_path)
    process = _start_trapping_child(tmp_path, "SIGINT", 42)
    os_module.killpg(process.pid, signal_module.SIGINT)
    assert process.wait(timeout=20) == 42


def test_exec_forwards_sigterm_sent_only_to_cockpit(tmp_path):
    import signal as signal_module

    _seed_cli_account(tmp_path)
    process = _start_trapping_child(tmp_path, "SIGTERM", 43)
    process.send_signal(signal_module.SIGTERM)
    assert process.wait(timeout=20) == 43


def test_exec_and_env_strip_modal_container_runtime_variables(tmp_path):
    import subprocess as subprocess_module
    import sys as sys_module

    _seed_cli_account(tmp_path)
    runtime = {"MODAL_TASK_ID": "ta-1", "MODAL_SYNC_ENTRYPOINT": "x", "MODAL_WORKER_ID": "w"}
    result = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, "-c",
             "import os; print(sorted(k for k in os.environ if k in ('MODAL_TASK_ID','MODAL_SYNC_ENTRYPOINT','MODAL_WORKER_ID')))"),
        env=_cli_env(tmp_path, **runtime), capture_output=True, text=True, check=True,
    )
    shell = subprocess_module.run(
        _cli(tmp_path, "env", "alpha"), env=_cli_env(tmp_path), capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
    assert {"unset MODAL_TASK_ID", "unset MODAL_SYNC_ENTRYPOINT"} <= set(shell.stdout.splitlines())


def test_current_json_reports_broken_config_as_json(tmp_path):
    import json as json_module
    import subprocess as subprocess_module

    (tmp_path / "home").mkdir()
    (tmp_path / ".modal.toml").write_text("[[[broken", encoding="utf-8")
    result = subprocess_module.run(_cli(tmp_path, "current", "--json"), env=_cli_env(tmp_path), capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "error" in json_module.loads(result.stdout)


def test_closed_stdout_pipe_does_not_print_traceback(tmp_path):
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    process = subprocess_module.Popen(
        _cli(tmp_path, "list"), env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, stderr=subprocess_module.PIPE
    )
    process.stdout.close()
    stderr = process.stderr.read().decode()
    process.wait(timeout=20)
    assert "Traceback" not in stderr


_COUNTING_CHILD = (
    "import pathlib, signal, sys, time\n"
    "count = 0\n"
    "def handler(*args):\n"
    "    global count\n"
    "    count += 1\n"
    "signal.signal(signal.SIGINT, handler)\n"
    "print('ready', flush=True)\n"
    "deadline = time.time() + 30\n"
    "while count == 0 and time.time() < deadline:\n"
    "    time.sleep(0.02)\n"
    "time.sleep(1.5)\n"
    "pathlib.Path(sys.argv[1]).write_text(str(count))\n"
    "sys.exit(42)\n"
)


def _counting_command(tmp_path, counter):
    import sys as sys_module

    child = tmp_path / "counting_child.py"
    child.write_text(_COUNTING_CHILD, encoding="utf-8")
    return _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, str(child), str(counter))


@pytest.mark.parametrize("target", ["process", "group"])
def test_exec_delivers_sigint_exactly_once_without_terminal(tmp_path, target):
    import os as os_module
    import signal as signal_module
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    counter = tmp_path / "count.txt"
    process = subprocess_module.Popen(
        _counting_command(tmp_path, counter), env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, start_new_session=True
    )
    assert process.stdout.readline().strip() == b"ready"
    if target == "group":
        os_module.killpg(process.pid, signal_module.SIGINT)
    else:
        process.send_signal(signal_module.SIGINT)
    assert process.wait(timeout=30) == 42
    assert counter.read_text() == "1"


def test_exec_delivers_terminal_ctrl_c_exactly_once(tmp_path):
    import os as os_module
    import pty
    import select

    _seed_cli_account(tmp_path)
    counter = tmp_path / "count.txt"
    command = _counting_command(tmp_path, counter)
    pid, master = pty.fork()
    if pid == 0:
        os_module.execve(command[0], command, _cli_env(tmp_path))
    output = b""
    while b"ready" not in output and select.select([master], [], [], 20)[0]:
        output += os_module.read(master, 1024)
    os_module.write(master, b"\x03")
    _, status = os_module.waitpid(pid, 0)
    os_module.close(master)
    assert os_module.waitstatus_to_exitcode(status) == 42
    assert counter.read_text() == "1"


def test_sigterm_during_transfer_removes_plaintext_staging_and_stops_modal(tmp_path):
    import os as os_module
    import signal as signal_module
    import subprocess as subprocess_module
    import time as time_module

    _seed_cli_account(tmp_path)
    subprocess_module.run(
        _cli(tmp_path, "add", "beta", "--token-id", "ak-beta-secret", "--token-secret", "-"),
        input="as-beta-secret\n", text=True, env=_cli_env(tmp_path), check=True, capture_output=True,
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "modal.pid"
    fake = bin_dir / "modal"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['volume', 'list']:\n"
        "    print(json.dumps([{'name': 'data'}] if os.environ['MODAL_PROFILE'] == 'alpha' else []))\n"
        "elif args[:2] == ['volume', 'ls']:\n"
        "    print(json.dumps([{'filename': 'secret.txt', 'type': 'file', 'size': 15}]))\n"
        "elif args[:2] == ['volume', 'get']:\n"
        "    pathlib.Path(args[-1], 'secret.txt').write_text('PLAINTEXT-DATA!')\n"
        "    pathlib.Path(os.environ['FAKE_MODAL_PID']).write_text(str(os.getpid()))\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = _cli_env(tmp_path, FAKE_MODAL_PID=str(marker))
    env["PATH"] = f"{bin_dir}{os_module.pathsep}{env['PATH']}"
    process = subprocess_module.Popen(
        _cli(tmp_path, "transfer", "alpha", "beta", "data", "--yes"),
        env=env, stdout=subprocess_module.DEVNULL, stderr=subprocess_module.DEVNULL, start_new_session=True,
    )
    deadline = time_module.time() + 30
    while not marker.exists() and time_module.time() < deadline:
        time_module.sleep(0.05)
    modal_pid = int(marker.read_text())
    process.send_signal(signal_module.SIGTERM)
    assert process.wait(timeout=30) == 128 + signal_module.SIGTERM

    leftovers = [path for path in (tmp_path / "store" / "tmp").rglob("*")]
    assert leftovers == []
    deadline = time_module.time() + 10
    alive = True
    while alive and time_module.time() < deadline:
        try:
            os_module.kill(modal_pid, 0)
            time_module.sleep(0.05)
        except ProcessLookupError:
            alive = False
    assert not alive


def test_backups_prune_keeps_newest_and_requires_confirmation(tmp_path, capsys):
    from modal_cockpit.cli import main

    base = ["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml")]
    (tmp_path / ".modal.toml").write_text('[alpha]\ntoken_id = "ak-a"\ntoken_secret = "as-a"\nactive = true\n', encoding="utf-8")
    for _ in range(5):
        assert main(base + ["backup"]) == 0
    backups_dir = tmp_path / "store" / "backups"
    newest = sorted(path.name for path in backups_dir.glob("*.mcbackup"))[-2:]

    assert main(base + ["backups", "--prune"]) == 2
    assert main(base + ["backups", "--prune", "--keep", "2"]) == 2
    assert len(list(backups_dir.glob("*.mcbackup"))) == 5
    assert main(base + ["backups", "--prune", "--keep", "2", "--yes"]) == 0
    assert sorted(path.name for path in backups_dir.glob("*.mcbackup")) == newest
    capsys.readouterr()
