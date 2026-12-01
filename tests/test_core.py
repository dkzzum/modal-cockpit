from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from modal_cockpit.core import ModalCockpit
from modal_cockpit.errors import (
    CockpitError,
    ConfigError,
    CryptoError,
    ExternalCommandError,
    StoreError,
)

from .conftest import read_toml


def test_add_switch_and_encrypted_at_rest(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]

    result = cockpit.switch("beta")
    assert result.changed is True
    assert result.backup_id is not None

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["token_secret"] == "as-alpha"

    mode = stat.S_IMODE((tmp_path / ".modal.toml").stat().st_mode)
    assert mode == 0o600

    encrypted_account = cockpit.store.account_path("beta").read_text(encoding="utf-8")
    assert "as-beta" not in encrypted_account
    assert '"ciphertext"' in encrypted_account

    backup_files = list((tmp_path / "store" / "backups").glob("*.mcbackup"))
    assert backup_files
    for path in backup_files:
        content = path.read_text(encoding="utf-8")
        assert '"ciphertext"' in content
        assert "as-alpha" not in content
        assert "as-beta" not in content


def test_capture_and_switch_preserve_comments_and_settings(cockpit, tmp_path: Path):
    original = textwrap.dedent(
        '''\
        # top-level comment
        [alpha]
        token_id = "ak-alpha" # inline comment
        token_secret = "as-alpha"
        loglevel = "DEBUG"
        active = true

        # beta comment
        [beta]
        token_id = "ak-beta"
        token_secret = "as-beta"
        logs_timeout = 30
        '''
    )
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(original, encoding="utf-8")

    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    cockpit.switch("beta")

    switched = config_path.read_text(encoding="utf-8")
    assert "# top-level comment" in switched
    assert "# inline comment" in switched
    assert "# beta comment" in switched
    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert data["beta"]["logs_timeout"] == 30
    assert data["alpha"]["loglevel"] == "DEBUG"
    assert "active" not in data["alpha"]


def test_switch_restores_missing_profile_from_encrypted_snapshot(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    result = cockpit.switch("beta")
    assert result.restored_missing_profile is True
    data = read_toml(config_path)
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_backup_restore_returns_exact_config_text(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    original = textwrap.dedent(
        '''\
        # carefully preserved backup
        [alpha]
        token_id = "ak-alpha"
        token_secret = "as-alpha"
        active = true
        '''
    )
    config_path.write_text(original, encoding="utf-8")
    backup_id = cockpit.backup_now(reason="test backup")
    assert backup_id

    modified = original + "\n[beta]\ntoken_id = \"ak-beta\"\n"
    config_path.write_text(modified, encoding="utf-8")
    pre_restore = cockpit.restore_backup(backup_id)

    assert pre_restore is not None
    assert config_path.read_text(encoding="utf-8") == original


def test_repeated_backups_have_unique_ids(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text('[alpha]\ntoken_id="a"\ntoken_secret="b"\nactive=true\n', encoding="utf-8")
    first = cockpit.backup_now(reason="same")
    second = cockpit.backup_now(reason="same")
    assert first != second


def test_invalid_toml_is_never_overwritten(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    broken = "[alpha\ntoken_id = "
    config_path.write_text(broken, encoding="utf-8")

    with pytest.raises(ConfigError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak", token_secret="as", activate=True)
    assert config_path.read_text(encoding="utf-8") == broken

    with pytest.raises(ConfigError):
        cockpit.backup_now()
    assert config_path.read_text(encoding="utf-8") == broken


@pytest.mark.parametrize("profile", ["work.prod", "team alpha", "кириллица"])
def test_profile_names_requiring_toml_quotes(cockpit, tmp_path: Path, profile: str):
    cockpit.add_token_account(profile, profile=None, token_id="ak-x", token_secret="as-x", activate=True)
    data = read_toml(tmp_path / ".modal.toml")
    assert profile in data
    assert data[profile]["active"] is True
    assert cockpit.store.load_account(profile)["modal_profile"] == profile


def test_adding_token_replaces_oauth_credentials(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            oauth_refresh_token = "refresh"
            oauth_client_id = "client"
            oauth_jwt_key = "jwt"
            server_url = "https://example.invalid"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha")
    data = read_toml(config_path)
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["server_url"] == "https://example.invalid"
    assert "oauth_refresh_token" not in data["alpha"]
    assert "oauth_client_id" not in data["alpha"]
    assert "oauth_jwt_key" not in data["alpha"]
    assert data["alpha"]["active"] is True


def test_capture_explicit_profiles_and_switch_repairs_multiple_active(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true

            [beta]
            token_id = "ak-beta"
            token_secret = "as-beta"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    cockpit.switch("beta")

    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]


def test_exec_uses_profile_without_global_switch(cockpit, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_TOKEN_ID", "override")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "override")

    output = tmp_path / "exec-env.txt"
    code = (
        "import os,sys,pathlib;"
        "pathlib.Path(sys.argv[1]).write_text("
        "os.environ.get('MODAL_PROFILE','')+'|'+os.environ.get('MODAL_CONFIG_PATH','')+'|'+os.environ.get('MODAL_TOKEN_ID',''),"
        "encoding='utf-8')"
    )
    rc = cockpit.exec("beta", [sys.executable, "-c", code, str(output)])

    assert rc == 0
    assert output.read_text(encoding="utf-8") == f"beta|{tmp_path / '.modal.toml'}|"
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]


def test_login_uses_isolated_temp_config_and_merges_result(cockpit, tmp_path: Path, monkeypatch):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            server_url = "https://modal.example.invalid"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "fake-modal-marker.txt"
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        textwrap.dedent(
            '''\
            #!/usr/bin/env python3
            import os, sys
            config = os.environ["MODAL_CONFIG_PATH"]
            with open(os.environ["FAKE_MODAL_MARKER"], "w", encoding="utf-8") as marker_file:
                marker_file.write(config)
            with open(config, "a", encoding="utf-8") as config_file:
                config_file.write('token_id = "ak-login"\\n')
                config_file.write('token_secret = "as-login"\\n')
            sys.exit(0)
            '''
        ),
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_MODAL_MARKER", str(marker))

    cockpit.login_with_modal_cli("beta", activate=True)

    used_temp_config = Path(marker.read_text(encoding="utf-8"))
    assert used_temp_config != config_path
    assert not used_temp_config.exists()

    data = read_toml(config_path)
    assert data["beta"]["token_id"] == "ak-login"
    assert data["beta"]["token_secret"] == "as-login"
    assert data["beta"]["server_url"] == "https://modal.example.invalid"
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert cockpit.store.load_account("beta")["section"]["token_id"] == "ak-login"


def seed_two_profiles(config_path: Path, beta_token: str, beta_secret: str) -> None:
    config_path.write_text(
        textwrap.dedent(
            f'''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true

            [beta]
            token_id = "{beta_token}"
            token_secret = "{beta_secret}"
            '''
        ),
        encoding="utf-8",
    )


def test_switch_without_force_preserves_newer_live_profile(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-live", "as-live")

    cockpit.switch("beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-live"
    assert cockpit.store.load_account("beta")["section"]["token_id"] == "ak-live"


def test_switch_force_snapshot_restores_saved_credentials(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-broken", "as-broken")

    cockpit.switch("beta", force_snapshot=True)

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-beta"
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_config_symlink_is_preserved(tmp_path: Path):
    real_config = tmp_path / "dotfiles" / "modal.toml"
    real_config.parent.mkdir()
    linked_config = tmp_path / ".modal.toml"
    linked_config.symlink_to(real_config)
    cockpit = ModalCockpit(store_home=tmp_path / "store", config_path=linked_config)

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert linked_config.is_symlink()
    assert read_toml(real_config)["alpha"]["active"] is True
    assert cockpit.config_path == real_config


def test_exec_missing_command_is_expected_error(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    with pytest.raises(ExternalCommandError):
        cockpit.exec("alpha", ["definitely-not-a-real-modal-cockpit-test-command"])


def test_current_status_distinguishes_file_and_env_profile(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_PROFILE", "beta")

    status = cockpit.current_status()

    assert status["file_active_profile"] == "alpha"
    assert status["active_profile"] == "beta"
    assert status["env_profile_override"] == "beta"


def test_concurrent_cli_adds_are_serialized(tmp_path: Path):
    store = tmp_path / "store"
    config = tmp_path / ".modal.toml"
    commands = [
        [
            sys.executable,
            "-m",
            "modal_cockpit",
            "--home",
            str(store),
            "--config-path",
            str(config),
            "add",
            f"acc{index}",
            "--token-id",
            f"ak-{index}",
            "--token-secret",
            f"as-{index}",
        ]
        for index in range(4)
    ]
    processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for command in commands]
    failures = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        if process.returncode != 0:
            failures.append(stderr.decode("utf-8", errors="replace") or stdout.decode("utf-8", errors="replace"))

    assert failures == []
    data = read_toml(config)
    assert sorted(data) == ["acc0", "acc1", "acc2", "acc3"]
    index_data = (store / "accounts-index.json").read_text(encoding="utf-8")
    for index in range(4):
        assert f"acc{index}" in index_data


def test_capture_honors_modal_profile_override(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.config_path.write_text(
        cockpit.config_path.read_text(encoding="utf-8").replace("[alpha]", "[alpha]").replace(
            "active = true", "active = true", 1
        )
        + '\n[gamma]\ntoken_id = "ak-gamma"\ntoken_secret = "as-gamma"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MODAL_PROFILE", "gamma")

    meta = cockpit.capture("captured")

    assert meta["modal_profile"] == "gamma"
    assert cockpit.store.load_account("captured")["section"]["token_id"] == "ak-gamma"


def install_fake_volume_modal(tmp_path: Path, monkeypatch, state: dict) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    state_path = tmp_path / "fake-modal-state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        textwrap.dedent(
            '''\
            #!/usr/bin/env python3
            import json
            import os
            import sys
            from pathlib import Path, PurePosixPath

            state_file = Path(os.environ["FAKE_MODAL_STATE"])
            state = json.loads(state_file.read_text(encoding="utf-8"))
            profile = os.environ["MODAL_PROFILE"]
            account = state.setdefault("profiles", {}).setdefault(profile, {"volumes": {}})
            volumes = account.setdefault("volumes", {})

            def content_to_bytes(content):
                if isinstance(content, str):
                    return content.encode("utf-8")
                if isinstance(content, dict) and isinstance(content.get("hex"), str):
                    return bytes.fromhex(content["hex"])
                raise TypeError("unsupported fake content")

            def bytes_to_content(data):
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError:
                    return {"hex": data.hex()}

            def clean_options(items):
                result = []
                force = False
                skip = False
                for index, item in enumerate(items):
                    if skip:
                        skip = False
                        continue
                    if item == "-e":
                        skip = True
                        continue
                    if item in ("--force", "-f"):
                        force = True
                        continue
                    if item == "--json":
                        continue
                    result.append(item)
                return result, force

            args, force = clean_options(sys.argv[1:])
            log_path = os.environ.get("FAKE_MODAL_LOG")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    log_file.write(json.dumps({
                        "argv": sys.argv[1:],
                        "profile": profile,
                        "modal_environment_present": bool(os.environ.get("MODAL_ENVIRONMENT")),
                        "token_id_present": bool(os.environ.get("MODAL_TOKEN_ID")),
                        "token_secret_present": bool(os.environ.get("MODAL_TOKEN_SECRET")),
                    }) + "\\n")
            if args[:2] == ["volume", "list"]:
                rows = [
                    {"name": name, "created_at": "2026-01-01", "created_by": "fake"}
                    for name in sorted(volumes)
                ]
                print(json.dumps(rows))
                sys.exit(0)
            if args[:2] == ["volume", "create"]:
                volumes.setdefault(args[2], {})
                state_file.write_text(json.dumps(state), encoding="utf-8")
                sys.exit(0)
            if args[:2] == ["volume", "ls"]:
                volume = args[2]
                list_path = args[3] if len(args) > 3 else "/"
                if volume not in volumes:
                    print("missing volume", file=sys.stderr)
                    sys.exit(2)
                prefix = "" if list_path in ("", "/", ".") else list_path.strip("/") + "/"
                entries = {}
                for relative, content in volumes[volume].items():
                    if not relative.startswith(prefix):
                        continue
                    rest_path = relative[len(prefix):]
                    if not rest_path:
                        continue
                    first, *rest = rest_path.split("/")
                    full_path = prefix + first
                    escaped = full_path.encode("unicode_escape").decode("utf-8")
                    if rest:
                        entries[full_path] = {"filename": escaped, "type": "dir", "created_modified": "x", "size": 0}
                    else:
                        entries[full_path] = {
                            "filename": escaped,
                            "type": "file",
                            "created_modified": "x",
                            "size": len(content_to_bytes(content)),
                        }
                print(json.dumps(list(entries.values())))
                sys.exit(0)
            if args[:2] == ["volume", "get"]:
                volume, remote_path, destination = args[2:5]
                if volume not in volumes:
                    print("missing source volume", file=sys.stderr)
                    sys.exit(2)
                if remote_path != "/":
                    print("fake modal supports only root transfer", file=sys.stderr)
                    sys.exit(2)
                root = Path(destination)
                root.mkdir(parents=True, exist_ok=True)
                print("fake modal download progress")
                corrupt = state.get("corrupt_downloads", {}).get(profile + ":" + volume, False)
                for relative, content in volumes[volume].items():
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    data = content_to_bytes(content)
                    if corrupt:
                        data += b"corruption"
                    target.write_bytes(data)
                sys.exit(0)
            if args[:2] == ["volume", "put"]:
                volume, local_path, remote_path = args[2:5]
                if volume not in volumes:
                    print("missing destination volume", file=sys.stderr)
                    sys.exit(2)
                print("fake modal upload progress")
                root = Path(local_path)
                updates = {}
                for source in root.rglob("*"):
                    if not source.is_file():
                        continue
                    relative = source.relative_to(root).as_posix()
                    if remote_path in ("/", "/."):
                        target = relative
                    else:
                        target = (PurePosixPath(remote_path) / relative).as_posix().lstrip("/")
                    updates[target] = bytes_to_content(source.read_bytes())
                if not force:
                    collisions = sorted(set(updates) & set(volumes[volume]))
                    if collisions:
                        print("destination files exist", file=sys.stderr)
                        sys.exit(3)
                volumes[volume].update(updates)
                state_file.write_text(json.dumps(state), encoding="utf-8")
                sys.exit(0)
            print("unsupported fake modal command: " + " ".join(sys.argv[1:]), file=sys.stderr)
            sys.exit(2)
            '''
        ),
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_MODAL_STATE", str(state_path))
    monkeypatch.setenv("FAKE_MODAL_LOG", str(tmp_path / "fake-modal-log.jsonl"))
    return state_path


def seed_transfer_accounts(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")


def test_transfer_volume_creates_destination_and_copies_files(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "hello", "dir/b.txt": "world"}}}, "beta": {"volumes": {}}}},
    )

    result = cockpit.transfer_volume("alpha", "beta", "data")

    assert result["created_volume"] is True
    assert result["files"] == 2
    assert result["bytes"] == 10
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["profiles"]["beta"]["volumes"]["data"] == {"a.txt": "hello", "dir/b.txt": "world"}
    assert not list((cockpit.store.root / "tmp").glob("volume-transfer-*"))


def test_transfer_all_volumes_copies_every_source_volume(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {
                "alpha": {"volumes": {"one": {"1.txt": "1"}, "two": {"nested/2.txt": "22"}}},
                "beta": {"volumes": {}},
            }
        },
    )

    results = cockpit.transfer_volumes("alpha", "beta", force=True)

    assert [item["source_volume"] for item in results] == ["one", "two"]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["profiles"]["beta"]["volumes"]["one"] == {"1.txt": "1"}
    assert state["profiles"]["beta"]["volumes"]["two"] == {"nested/2.txt": "22"}


def test_transfer_volume_collision_requires_force(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {
                "alpha": {"volumes": {"data": {"a.txt": "new"}}},
                "beta": {"volumes": {"data": {"a.txt": "old"}}},
            }
        },
    )

    with pytest.raises(CockpitError, match="уже содержит данные"):
        cockpit.transfer_volume("alpha", "beta", "data")

    result = cockpit.transfer_volume("alpha", "beta", "data", force=True)
    assert result["created_volume"] is False


def test_transfer_volume_rejects_same_source_and_destination(cockpit):
    seed_transfer_accounts(cockpit)
    with pytest.raises(CockpitError):
        cockpit.transfer_volume("alpha", "alpha", "data")


def read_fake_modal_log(tmp_path: Path) -> list[dict]:
    log_path = tmp_path / "fake-modal-log.jsonl"
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def test_transfer_preflight_prevents_download_to_non_empty_destination(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {
                "alpha": {"volumes": {"data": {"a.txt": "new"}}},
                "beta": {"volumes": {"data": {"a.txt": "old"}}},
            }
        },
    )

    with pytest.raises(CockpitError):
        cockpit.transfer_volume("alpha", "beta", "data")

    commands = [entry["argv"][:2] for entry in read_fake_modal_log(tmp_path)]
    assert ["volume", "get"] not in commands
    assert ["volume", "put"] not in commands


def test_transfer_force_is_upload_only_and_environment_is_scrubbed(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "new"}}}, "beta": {"volumes": {}}}},
    )
    monkeypatch.setenv("MODAL_ENVIRONMENT", "wrong-env")
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-env")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-env")

    cockpit.transfer_volume("alpha", "beta", "data", force=True)

    entries = read_fake_modal_log(tmp_path)
    get_entries = [entry for entry in entries if entry["argv"][:2] == ["volume", "get"]]
    put_entries = [entry for entry in entries if entry["argv"][:2] == ["volume", "put"]]
    assert get_entries and "--force" not in get_entries[0]["argv"]
    assert put_entries and "--force" in put_entries[0]["argv"]
    assert put_entries[0]["argv"][-1] == "/."
    assert all(not entry["modal_environment_present"] for entry in entries)
    assert all(not entry["token_id_present"] for entry in entries)
    assert all(not entry["token_secret_present"] for entry in entries)


def test_staging_tree_rejects_symlink_without_following_it(tmp_path: Path):
    outside = tmp_path / "outside-secret"
    outside.write_text("secret", encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "link").symlink_to(outside)

    with pytest.raises(CockpitError, match="symlink/special"):
        ModalCockpit._inspect_staging_tree(staging)

    assert outside.read_text(encoding="utf-8") == "secret"


def test_transfer_verify_redownloads_destination_and_compares_hashes(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "hello", "dir/b.txt": "world"}}}, "beta": {"volumes": {}}}},
    )

    result = cockpit.transfer_volume("alpha", "beta", "data", verify=True)

    assert result["verified"] is True
    entries = read_fake_modal_log(tmp_path)
    get_entries = [entry for entry in entries if entry["argv"][:2] == ["volume", "get"]]
    assert len(get_entries) == 2
    assert [entry["profile"] for entry in get_entries] == ["alpha", "beta"]


def test_build_exec_environment_scrubbed_transport_overrides(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        monkeypatch.setenv(name, "unsafe-override")

    env = cockpit.build_exec_environment("alpha")

    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        assert name not in env


def test_remove_account_does_not_require_decrypting_corrupted_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    account_path = cockpit.store.account_path("alpha")
    account_path.write_text("corrupted", encoding="utf-8")

    result = cockpit.remove_account("alpha")

    assert result["alias"] == "alpha"
    assert "alpha" not in cockpit.store.load_index()["accounts"]


def test_list_accounts_survives_broken_modal_config(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.config_path.write_text("broken = [", encoding="utf-8")

    data = cockpit.list_accounts()

    assert data["active_error"] is not None
    assert data["accounts"][0]["alias"] == "alpha"
    assert data["accounts"][0]["present_in_config"] is False


def test_transfer_binary_zero_byte_and_hidden_files_round_trip(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {
                "alpha": {
                    "volumes": {
                        "data": {
                            "binary.bin": {"hex": "000102fffe80"},
                            "empty": "",
                            ".hidden": "secret",
                            "nested/.hidden2": {"hex": "00ff"},
                        }
                    }
                },
                "beta": {"volumes": {}},
            }
        },
    )

    result = cockpit.transfer_volume("alpha", "beta", "data", verify=True)

    assert result["files"] == 4
    assert result["verified"] is True
    state = json.loads(state_path.read_text(encoding="utf-8"))
    copied = state["profiles"]["beta"]["volumes"]["data"]
    assert copied["binary.bin"] == {"hex": "000102fffe80"}
    assert copied["empty"] == ""
    assert copied[".hidden"] == "secret"
    assert copied["nested/.hidden2"] == {"hex": "00ff"}


def test_transfer_empty_volume_creates_destination_without_upload(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"empty": {}}}, "beta": {"volumes": {}}}},
    )

    result = cockpit.transfer_volume("alpha", "beta", "empty")

    assert result["files"] == 0
    assert result["created_volume"] is True
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["profiles"]["beta"]["volumes"]["empty"] == {}
    entries = read_fake_modal_log(tmp_path)
    assert not [entry for entry in entries if entry["argv"][:2] == ["volume", "put"]]


def test_transfer_modal_progress_goes_to_stderr_not_stdout(cockpit, tmp_path: Path, monkeypatch, capfd):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "new"}}}, "beta": {"volumes": {}}}},
    )

    cockpit.transfer_volume("alpha", "beta", "data")

    captured = capfd.readouterr()
    assert captured.out == ""
    assert "fake modal download progress" in captured.err
    assert "fake modal upload progress" in captured.err


def test_transfer_all_volumes_preflights_later_collision_before_first_copy(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {
                "alpha": {"volumes": {"one": {"1": "1"}, "two": {"2": "2"}}},
                "beta": {"volumes": {"two": {"existing": "collision"}}},
            }
        },
    )

    with pytest.raises(CockpitError, match="уже содержит данные"):
        cockpit.transfer_volumes("alpha", "beta")

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "one" not in state["profiles"]["beta"]["volumes"]


def test_transfer_all_volumes_error_includes_failed_and_completed_volumes(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"one": {"1": "1"}, "two": {"2": "2"}}}, "beta": {"volumes": {}}}},
    )
    original_transfer = cockpit._transfer_volume_unlocked

    def fail_second(*args, **kwargs):
        if args[2] == "two":
            raise ExternalCommandError("injected upload failure")
        return original_transfer(*args, **kwargs)

    monkeypatch.setattr(cockpit, "_transfer_volume_unlocked", fail_second)

    with pytest.raises(CockpitError) as excinfo:
        cockpit.transfer_volumes("alpha", "beta")

    message = str(excinfo.value)
    assert "'two'" in message
    assert "1/2" in message
    assert "one" in message


def test_list_volume_names_fails_closed_on_malformed_json(cockpit, monkeypatch):
    seed_transfer_accounts(cockpit)

    class Completed:
        stdout = "not-json"

    monkeypatch.setattr(cockpit, "_run_modal", lambda *args, **kwargs: Completed())
    with pytest.raises(ExternalCommandError, match="некорректный JSON"):
        cockpit.list_volume_names("alpha")

    class BadRows:
        stdout = '[{"no_name": "x"}]'

    monkeypatch.setattr(cockpit, "_run_modal", lambda *args, **kwargs: BadRows())
    with pytest.raises(ExternalCommandError, match="неожиданную строку JSON"):
        cockpit.list_volume_names("alpha")


def test_transfer_custom_staging_dir_is_used_and_cleaned(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "new"}}}, "beta": {"volumes": {}}}},
    )
    staging_parent = tmp_path / "large-disk"

    cockpit.transfer_volume("alpha", "beta", "data", staging_parent=staging_parent)

    assert staging_parent.exists()
    assert not list(staging_parent.glob("volume-transfer-*"))
    assert not list(staging_parent.glob("volume-verify-*"))


def test_login_environment_scrubs_credential_and_transport_overrides(cockpit, tmp_path: Path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "login-env.json"
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        textwrap.dedent(
            '''\
            #!/usr/bin/env python3
            import json, os, sys
            names = [
                "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_ENVIRONMENT",
                "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY",
            ]
            with open(os.environ["FAKE_MODAL_ENV_MARKER"], "w", encoding="utf-8") as marker_file:
                json.dump({name: bool(os.environ.get(name)) for name in names}, marker_file)
            with open(os.environ["MODAL_CONFIG_PATH"], "a", encoding="utf-8") as config_file:
                config_file.write('token_id = "ak-login"\\n')
                config_file.write('token_secret = "as-login"\\n')
            sys.exit(0)
            '''
        ),
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_MODAL_ENV_MARKER", str(marker))
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-env")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-env")
    monkeypatch.setenv("MODAL_ENVIRONMENT", "wrong-env")
    monkeypatch.setenv("MODAL_SERVER_URL", "https://wrong.example")

    cockpit.login_with_modal_cli("beta")

    env_flags = json.loads(marker.read_text(encoding="utf-8"))
    assert not any(env_flags.values())


def test_toml_datetime_values_round_trip_through_encrypted_snapshot(cockpit, tmp_path: Path):
    cockpit.config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            custom_time = 2024-01-01T00:00:00Z
            custom_date = 2024-01-02
            active = true
            '''
        ),
        encoding="utf-8",
    )
    cockpit.capture("alpha")
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta", activate=True)
    cockpit.config_path.write_text(
        cockpit.config_path.read_text(encoding="utf-8").replace('custom_time = 2024-01-01T00:00:00Z\n', ''),
        encoding="utf-8",
    )

    result = cockpit.switch("alpha", force_snapshot=True)

    assert result.changed is True
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["custom_time"].isoformat() == "2024-01-01T00:00:00+00:00"
    assert data["alpha"]["custom_date"].isoformat() == "2024-01-02"


def test_cli_transfer_json_stdout_is_machine_parseable(cockpit, tmp_path: Path, monkeypatch, capfd):
    from modal_cockpit.cli import main

    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "new"}}}, "beta": {"volumes": {}}}},
    )

    rc = main([
        "--home", str(cockpit.store.root),
        "--config-path", str(cockpit.config_path),
        "transfer", "alpha", "beta", "data", "--yes", "--json", "--verify",
    ])

    captured = capfd.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["total_volumes"] == 1
    assert payload["volumes"][0]["verified"] is True
    assert "fake modal download progress" in captured.err
    assert "fake modal upload progress" in captured.err


def test_corrupted_backup_is_reported_without_crashing_backup_listing(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    backup_id = cockpit.backup_now()
    backup_path = cockpit.store.backups_dir / backup_id
    envelope = json.loads(backup_path.read_text(encoding="utf-8"))
    envelope["ciphertext"] = envelope["ciphertext"][:-8] + "AAAA"
    backup_path.write_text(json.dumps(envelope), encoding="utf-8")

    backups = cockpit.store.list_backups()

    assert backups[0]["id"] == backup_id
    assert "error" in backups[0]


def test_corrupted_account_fails_switch_but_can_be_removed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.account_path("alpha").write_text("not-json", encoding="utf-8")

    with pytest.raises(CockpitError):
        cockpit.switch("alpha")

    cockpit.remove_account("alpha")
    assert cockpit.store.load_index()["accounts"] == {}


def test_corrupted_index_fails_closed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.index_path.write_text("not-json", encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.list_accounts()


def test_doctor_reports_stale_plaintext_transfer_directories(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    stale = cockpit.store.root / "tmp" / "volume-transfer-stale"
    stale.mkdir(parents=True)
    (stale / "plain.txt").write_text("plaintext", encoding="utf-8")

    checks = cockpit.doctor()

    temporary = [item for item in checks if item["name"] == "temporary-files"]
    assert temporary and temporary[0]["level"] == "warn"


def test_transfer_verify_detects_destination_download_mismatch(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {"alpha": {"volumes": {"data": {"a.txt": "hello"}}}, "beta": {"volumes": {}}},
            "corrupt_downloads": {"beta:data": True},
        },
    )

    with pytest.raises(CockpitError, match="verification failed"):
        cockpit.transfer_volume("alpha", "beta", "data", verify=True)

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["profiles"]["beta"]["volumes"]["data"]["a.txt"] == "hello"


def test_package_version_matches_project_metadata():
    import tomllib

    import modal_cockpit

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))

    assert modal_cockpit.__version__ == project["project"]["version"]


def test_inventory_rejects_traversal_and_unsupported_entries(cockpit, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    monkeypatch.setattr(ModalCockpit, "_filesystem_collision_flags", lambda self, root: (False, False))

    def rows(entries):
        return [{"filename": path, "type": kind, "size": 1} for path, kind in entries]

    monkeypatch.setattr(cockpit, "list_volume_entries", lambda *a, **k: rows([("../evil", "file")]))
    with pytest.raises(CockpitError, match="небезопасный"):
        cockpit.inventory_volume("alpha", "data", collision_root=tmp_path)

    monkeypatch.setattr(cockpit, "list_volume_entries", lambda *a, **k: rows([("link", "link")]))
    with pytest.raises(CockpitError, match="unsupported entry"):
        cockpit.inventory_volume("alpha", "data", collision_root=tmp_path)


def test_inventory_rejects_case_and_unicode_collisions(cockpit, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    monkeypatch.setattr(ModalCockpit, "_filesystem_collision_flags", lambda self, root: (True, True))
    monkeypatch.setattr(
        cockpit,
        "list_volume_entries",
        lambda *a, **k: [
            {"filename": "Foo.txt", "type": "file", "size": 1},
            {"filename": "foo.txt", "type": "file", "size": 1},
        ],
    )

    with pytest.raises(CockpitError, match="конфликтуют"):
        cockpit.inventory_volume("alpha", "data", collision_root=tmp_path)


def test_invalid_destination_volume_fails_before_any_modal_command(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    with pytest.raises(CockpitError, match="destination Modal volume"):
        cockpit.transfer_volume("alpha", "beta", "data", destination_volume="bad/name")


def test_duplicate_profile_binding_is_rejected_before_config_mutation(cockpit):
    cockpit.add_token_account("alpha", profile="shared", token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = cockpit.config_path.read_text(encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.add_token_account("beta", profile="shared", token_id="ak-beta", token_secret="as-beta")

    assert cockpit.config_path.read_text(encoding="utf-8") == before
    assert "beta" not in cockpit.store.load_index()["accounts"]


def test_corrupt_key_is_rejected_before_first_plaintext_config_write(cockpit):
    cockpit.store.ensure_layout()
    cockpit.store.key_path.write_text("not-valid-base64\n", encoding="utf-8")

    with pytest.raises(CryptoError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert not cockpit.config_path.exists()
    assert "alpha" not in cockpit.store.load_index()["accounts"]


def test_empty_modal_json_stdout_fails_closed(cockpit, monkeypatch):
    import subprocess

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    monkeypatch.setattr(
        cockpit,
        "_run_modal",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=""),
    )

    with pytest.raises(ExternalCommandError, match="пустой stdout"):
        cockpit.list_volume_names("alpha")


def test_valid_json_but_semantically_corrupt_index_fails_closed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.index_path.write_text('{"version":1,"current_account":null,"accounts":{"alpha":"bad"}}\n', encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.list_accounts()


def test_restore_multiple_active_backup_and_protects_newer_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-old", token_secret="as-old", activate=True)
    backup_id = cockpit.backup_now()
    text = cockpit.config_path.read_text(encoding="utf-8").replace("ak-old", "ak-new").replace("as-old", "as-new")
    cockpit.config_path.write_text(text, encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-new"
    cockpit.sync()
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-new"


def test_restore_backup_of_multiple_active_state(cockpit, tmp_path: Path):
    original = '[a]\nactive = true\n\n[b]\nactive = true\n'
    cockpit.config_path.write_text(original, encoding="utf-8")
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text('[x]\nactive = true\n', encoding="utf-8")
    cockpit.restore_backup(backup_id)
    assert cockpit.config_path.read_text(encoding="utf-8") == original


def test_partial_auth_import_and_corrupt_snapshot_fail_before_config_write(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = cockpit.config_path.read_text(encoding="utf-8")
    with pytest.raises(StoreError):
        cockpit.import_profile_section("alpha", profile="alpha", section={"oauth_client_secret": "x"}, reason="t")
    cockpit.store.account_path("alpha").write_text("corrupted", encoding="utf-8")
    with pytest.raises(CryptoError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak-new", token_secret="as-new")
    assert cockpit.config_path.read_text(encoding="utf-8") == before


def test_settings_only_or_damaged_live_auth_does_not_erase_credentialed_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    original = cockpit.config_path.read_text(encoding="utf-8")
    damaged = original.replace('token_secret = "as-alpha"\n', '')
    cockpit.config_path.write_text(damaged, encoding="utf-8")
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_secret"] == "as-alpha"
    cockpit.config_path.write_text(original.replace('token_id = "ak-alpha"\n', '').replace('token_secret = "as-alpha"\n', ''), encoding="utf-8")
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-alpha"


def test_reserved_type_tag_shaped_user_table_survives_snapshot(cockpit):
    cockpit.config_path.write_text(
        '[alpha]\ntoken_id="ak"\ntoken_secret="as"\nactive=true\n[alpha.metadata]\n__modal_cockpit_toml_type__="date"\nvalue="2024-01-01"\n',
        encoding="utf-8",
    )
    cockpit.capture("alpha")
    assert isinstance(cockpit.store.load_account("alpha")["section"]["metadata"], dict)


def test_inline_table_profile_can_switch(cockpit):
    cockpit.config_path.write_text('alpha = { token_id = "ak", token_secret = "as", active = true }\n', encoding="utf-8")
    cockpit.capture("alpha")
    result = cockpit.switch("alpha")
    assert result.modal_profile == "alpha"


def test_streaming_modal_output_redacts_token_like_and_exact_secret(cockpit, tmp_path: Path, monkeypatch, capfd):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha-secret", token_secret="as-alpha-secret", activate=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    modal = bin_dir / "modal"
    modal.write_text('#!/bin/sh\necho "ak-alpha-secret as-alpha-secret" >&2\nexit 3\n', encoding="utf-8")
    modal.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(ExternalCommandError):
        cockpit._run_modal("alpha", ["volume", "get"])

    captured = capfd.readouterr()
    assert "ak-alpha-secret" not in captured.err
    assert "as-alpha-secret" not in captured.err
    assert "[redacted]" in captured.err


def test_transfer_journal_removed_after_success_and_failure(cockpit, monkeypatch, tmp_path: Path):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"vol1": {"a.txt": "hello"}}}, "beta": {"volumes": {}}}},
    )
    tmp_dir = cockpit.store.root / "tmp"

    cockpit.transfer_volume("alpha", "beta", "vol1")
    assert not list(tmp_dir.glob("transfer-journal-*.json"))

    monkeypatch.setattr(ModalCockpit, "_inspect_staging_tree", staticmethod(lambda *a, **k: (_ for _ in ()).throw(CockpitError("boom"))))
    with pytest.raises(CockpitError):
        cockpit.transfer_volume("alpha", "beta", "vol1", force=True)
    assert not list(tmp_dir.glob("transfer-journal-*.json"))


def test_doctor_detects_orphaned_transfer_journal(cockpit, tmp_path: Path):
    parent = tmp_path / "staging"
    parent.mkdir()
    (parent / "volume-transfer-leftover").mkdir()
    journal = {
        "schema_version": 1,
        "phase": "transfer",
        "volume": "vol1",
        "staging_parent": str(parent),
        "pid": 99999999,
        "created_at": "2024-01-01T00:00:00Z",
    }
    tmp_dir = cockpit.store.root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "transfer-journal-99999999-deadbeef.json").write_text(json.dumps(journal), encoding="utf-8")

    checks = cockpit.doctor()
    journal_checks = [c for c in checks if c["name"] == "transfer-journal"]
    assert journal_checks
    assert journal_checks[0]["level"] == "warn"
    assert "volume-transfer-leftover" in journal_checks[0]["message"]


TWO_ACCOUNTS = (
    '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n\n'
    '[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\n'
)


def seed_alpha_beta(cockpit):
    cockpit.config_path.write_text(TWO_ACCOUNTS, encoding="utf-8")
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")


def test_switch_repairs_damaged_live_section_instead_of_erasing_snapshot(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', ""), encoding="utf-8")

    cockpit.switch("beta")

    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta"


def test_failed_sync_keeps_restore_protection(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    assert cockpit.store.load_index()["restore_protection"].keys() == {"beta"}

    restored = cockpit.config_path.read_text(encoding="utf-8")
    cockpit.config_path.write_text("[[broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        cockpit.sync()
    assert cockpit.store.load_index().get("restore_protection")

    cockpit.config_path.write_text(restored, encoding="utf-8")
    cockpit.switch("alpha")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_protection_survives_switch_and_keeps_post_restore_rotation(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)

    cockpit.switch("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert not cockpit.store.load_index().get("restore_protection")

    cockpit.restore_backup(backup_id)
    rotated = cockpit.config_path.read_text(encoding="utf-8").replace('"as-beta"', '"as-beta-rotated"')
    cockpit.config_path.write_text(rotated, encoding="utf-8")
    cockpit.ensure_profile_present("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-rotated"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-rotated"


def test_corrupt_snapshot_of_other_account_does_not_block_switch(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.store.account_path("beta").write_text("garbage", encoding="utf-8")
    result = cockpit.switch("alpha")
    assert result.modal_profile == "alpha"


def test_restore_rejects_foreign_config_backup_without_side_effects(cockpit, tmp_path: Path):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    other = ModalCockpit(store_home=cockpit.store.root, config_path=tmp_path / "other.toml")
    (tmp_path / "other.toml").write_text('[x]\nactive = true\n', encoding="utf-8")
    before = sorted(cockpit.store.backups_dir.glob("*.mcbackup"))

    with pytest.raises(ConfigError):
        other.restore_backup(backup_id)

    assert sorted(cockpit.store.backups_dir.glob("*.mcbackup")) == before
    assert (tmp_path / "other.toml").read_text(encoding="utf-8") == '[x]\nactive = true\n'
    assert not cockpit.store.load_index().get("restore_protection")


def test_backup_with_valid_envelope_but_wrong_digest_is_rejected(cockpit):
    from modal_cockpit.store import BACKUP_KIND, canonical_json_bytes

    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    payload = cockpit.store.read_backup(backup_id)
    payload["text"] = payload["text"].replace("as-alpha", "as-evil")
    path = cockpit.store.backups_dir / backup_id
    path.write_text(cockpit.store.cipher.encrypt(BACKUP_KIND, canonical_json_bytes(payload)), encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.store.read_backup(backup_id)
    with pytest.raises(StoreError, match="идентификатор"):
        cockpit.store.read_backup("../backups/" + backup_id)


def test_config_changed_during_operation_is_not_overwritten(cockpit, monkeypatch):
    import modal_cockpit.core as core_module

    seed_alpha_beta(cockpit)
    original_render = core_module.render_toml

    def racing_render(doc):
        cockpit.config_path.write_text(TWO_ACCOUNTS + "\n[gamma]\nserver_url = 'x'\n", encoding="utf-8")
        return original_render(doc)

    monkeypatch.setattr(core_module, "render_toml", racing_render)
    with pytest.raises(ConfigError):
        cockpit.switch("beta")
    assert "gamma" in read_toml(cockpit.config_path)


def test_exec_environment_strips_terminal_forcing_variables(cockpit, monkeypatch):
    seed_alpha_beta(cockpit)
    for name in ("FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"):
        monkeypatch.setenv(name, "1")
    env = cockpit.build_exec_environment("alpha")
    assert not {"FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"} & set(env)


def test_names_with_unencodable_characters_are_rejected():
    from modal_cockpit.store import validate_name

    with pytest.raises(StoreError, match="UTF-8"):
        validate_name("\ud800", label="имя аккаунта")


def test_streaming_redaction_never_splits_a_secret_across_chunks(cockpit, tmp_path: Path, capfd):
    seed_alpha_beta(cockpit)
    script = tmp_path / "emit.py"
    leaked = []
    for pad in range(7880, 7960, 3):
        script.write_text(
            f"import sys\nsys.stdout.write('x' * {pad} + ' as-beta-not-alias as-alpha ' + 'y' * 5000)\n",
            encoding="utf-8",
        )
        cockpit._run_modal_streaming_redacted([sys.executable, str(script)], dict(os.environ), "alpha")
        err = capfd.readouterr().err
        if "beta-not-alias" in err or "alpha " in err.replace("[redacted]", ""):
            leaked.append(pad)
    assert leaked == []


def test_transfer_rejects_corrupted_source_download_before_upload(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {
            "profiles": {"alpha": {"volumes": {"data": {"a.txt": "hello"}}}, "beta": {"volumes": {}}},
            "corrupt_downloads": {"alpha:data": True},
        },
    )
    with pytest.raises(CockpitError, match="incomplete"):
        cockpit.transfer_volume("alpha", "beta", "data")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["profiles"]["beta"]["volumes"].get("data", {}) == {}


def test_verify_flags_unexpected_destination_files_without_force(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"data": {"a.txt": "hello"}}}, "beta": {"volumes": {}}}},
    )
    original_manifest = ModalCockpit._file_manifest

    def manifest_with_intruder(self, root, files):
        result = original_manifest(self, root, files)
        if Path(root).name.startswith("volume-verify-"):
            result["intruder.txt"] = (1, "0" * 64)
        return result

    monkeypatch.setattr(ModalCockpit, "_file_manifest", manifest_with_intruder)
    with pytest.raises(CockpitError, match="intruder.txt"):
        cockpit.transfer_volume("alpha", "beta", "data", verify=True)


def test_restoring_current_state_drops_stale_protection(cockpit):
    seed_alpha_beta(cockpit)
    current_backup = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    newer_backup = cockpit.backup_now()
    cockpit.restore_backup(current_backup)
    assert cockpit.store.load_index().get("restore_protection")
    cockpit.restore_backup(newer_backup)
    assert not cockpit.store.load_index().get("restore_protection")


def test_failed_restore_never_marks_current_live_credentials_as_stale(cockpit, monkeypatch):
    seed_alpha_beta(cockpit)
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    backup_id = cockpit.backup_now()

    def concurrent_change(*args, **kwargs):
        raise ConfigError("simulated concurrent modification")

    monkeypatch.setattr(cockpit, "_write_config_transaction", concurrent_change)
    with pytest.raises(ConfigError):
        cockpit.restore_backup(backup_id)
    monkeypatch.undo()

    cockpit.ensure_profile_present("beta")
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_explicit_sync_reports_unreadable_snapshot(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.store.account_path("beta").write_text("garbage", encoding="utf-8")
    with pytest.raises(CryptoError):
        cockpit.sync()


def test_switch_reports_only_really_synced_accounts(cockpit):
    seed_alpha_beta(cockpit)
    assert "beta" not in cockpit.switch("beta", force_snapshot=True).synced_accounts
    assert "alpha" in cockpit.switch("alpha").synced_accounts


def test_remove_drops_restore_protection_entry(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    cockpit.remove_account("beta")
    assert "beta" not in (cockpit.store.load_index().get("restore_protection") or {})


def test_second_restore_of_same_old_section_keeps_protection(cockpit):
    seed_alpha_beta(cockpit)
    first = cockpit.backup_now()
    second = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(first)
    cockpit.restore_backup(second)
    cockpit.ensure_profile_present("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_repair_keeps_newer_complete_live_token_and_drops_conflicting_oauth(cockpit):
    seed_alpha_beta(cockpit)
    damaged = TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', 'token_secret = "as-beta-new"\noauth_refresh_token = "x"\n')
    cockpit.config_path.write_text(damaged, encoding="utf-8")

    cockpit.ensure_profile_present("beta")

    beta = read_toml(cockpit.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert "oauth_refresh_token" not in beta
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_keeps_restored_settings_but_never_regresses_credentials(cockpit):
    seed_alpha_beta(cockpit)
    with_setting = TWO_ACCOUNTS.replace('[beta]\n', '[beta]\nenvironment = "restored-env"\n')
    cockpit.config_path.write_text(with_setting, encoding="utf-8")
    cockpit.sync()
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)

    edited = cockpit.config_path.read_text(encoding="utf-8").replace('"restored-env"', '"edited-after-restore"')
    cockpit.config_path.write_text(edited, encoding="utf-8")
    cockpit.switch("beta")

    beta = read_toml(cockpit.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert beta["environment"] == "edited-after-restore"
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_does_not_protect_snapshot_older_than_backup(cockpit, monkeypatch):
    import modal_cockpit.store as store_module

    clock = iter(f"2026-01-01T00:00:{second:02d}Z" for second in range(60))
    monkeypatch.setattr(store_module, "utc_now", lambda: next(clock))
    seed_alpha_beta(cockpit)
    old_backup = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-unsynced"), encoding="utf-8")
    newer_backup = cockpit.backup_now()
    cockpit.restore_backup(old_backup)
    cockpit.restore_backup(newer_backup)

    cockpit.ensure_profile_present("beta")
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-unsynced"


def test_streaming_output_is_shown_promptly_not_buffered(cockpit, tmp_path: Path):
    import select
    import threading

    seed_alpha_beta(cockpit)
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\nprint('open this URL', flush=True)\ntime.sleep(5)\n", encoding="utf-8")
    read_fd, write_fd = os.pipe()
    saved = os.dup(2)
    os.dup2(write_fd, 2)
    try:
        worker = threading.Thread(
            target=cockpit._run_modal_streaming_redacted, args=([sys.executable, str(script)], dict(os.environ), "alpha")
        )
        worker.start()
        ready, _, _ = select.select([read_fd], [], [], 3)
        early = os.read(read_fd, 4096) if ready else b""
        worker.join()
    finally:
        os.dup2(saved, 2)
        os.close(write_fd)
        os.close(read_fd)
    assert b"open this URL" in early


def test_login_output_is_redacted(cockpit, tmp_path: Path, monkeypatch, capfd):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "print('created token ak-leakedtoken123 as-leakedsecret456', flush=True)\n"
        "with open(os.environ['MODAL_CONFIG_PATH'], 'a', encoding='utf-8') as f:\n"
        "    f.write('token_id = \"ak-login\"\\ntoken_secret = \"as-login\"\\n')\n",
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    cockpit.login_with_modal_cli("beta", activate=True)

    captured = capfd.readouterr()
    assert "leakedsecret456" not in captured.out + captured.err
    assert "leakedtoken123" not in captured.out + captured.err


def test_switch_without_changes_does_not_create_backup(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.switch("beta")
    before = sorted(cockpit.store.backups_dir.glob("*.mcbackup"))

    result = cockpit.switch("beta")

    assert result.changed is False
    assert result.backup_id is None
    assert sorted(cockpit.store.backups_dir.glob("*.mcbackup")) == before


@pytest.mark.parametrize(
    "config",
    [
        'alpha.token_id = "ak-alpha"\nalpha.token_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n',
        '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n\n[alpha.extra]\nkey = 1\n',
    ],
)
def test_switch_supports_dotted_and_out_of_order_profile_tables(cockpit, config):
    cockpit.config_path.write_text(config, encoding="utf-8")
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    before = read_toml(cockpit.config_path)

    cockpit.switch("alpha")

    after = read_toml(cockpit.config_path)
    assert after["alpha"].pop("active") is True
    assert before["beta"].pop("active") is True
    assert after == before
    with pytest.raises(ConfigError, match="обычной секцией"):
        cockpit.switch("alpha", force_snapshot=True)
    assert read_toml(cockpit.config_path)["alpha"]["active"] is True


def test_volume_file_names_are_escaped_in_error_messages(cockpit, tmp_path: Path):
    hostile = "evil\x1b[2J\x1b]0;owned\x07.txt"
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(CockpitError) as error:
        ModalCockpit._validate_downloaded_inventory({hostile: ("file", 1)}, staging, volume="data")
    assert "\x1b" not in str(error.value) and "\x07" not in str(error.value)
    assert "evil" in str(error.value)


def test_batch_transfer_rejects_unusable_volume_names_before_copying(cockpit, tmp_path: Path, monkeypatch):
    seed_transfer_accounts(cockpit)
    state_path = install_fake_volume_modal(
        tmp_path,
        monkeypatch,
        {"profiles": {"alpha": {"volumes": {"aaa": {"a.txt": "1"}, "ap-" + "Z" * 22: {"b.txt": "2"}}}, "beta": {"volumes": {}}}},
    )
    with pytest.raises(CockpitError, match="ap-ZZZ"):
        cockpit.transfer_volumes("alpha", "beta")
    assert json.loads(state_path.read_text(encoding="utf-8"))["profiles"]["beta"]["volumes"] == {}


def test_lock_files_are_private_even_with_permissive_umask(cockpit):
    previous = os.umask(0)
    try:
        seed_alpha_beta(cockpit)
        cockpit.switch("beta")
    finally:
        os.umask(previous)
    for path in cockpit.store.root.rglob("*"):
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path


def test_doctor_reports_interrupted_config_write_leftovers(cockpit):
    seed_alpha_beta(cockpit)
    leftover = cockpit.config_path.parent / f".{cockpit.config_path.name}.123.abc.tmp"
    leftover.write_text("token_secret = 'as-alpha'\n", encoding="utf-8")
    checks = {item["name"]: item for item in cockpit.doctor()}
    assert checks["config-temp-files"]["level"] == "warn"
    assert "as-alpha" not in checks["config-temp-files"]["message"]


def test_interrupted_atomic_write_removes_its_temp_file(tmp_path: Path, monkeypatch):
    import modal_cockpit.atomic as atomic_module

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(atomic_module.os, "replace", interrupted)
    target = tmp_path / "secret.toml"
    with pytest.raises(KeyboardInterrupt):
        atomic_module.write_text_atomic(target, "token_secret = 'x'\n")
    assert list(tmp_path.iterdir()) == []
