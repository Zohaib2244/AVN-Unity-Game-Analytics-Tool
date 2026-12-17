"""Exercise copied owner scripts with fake git/Docker; never release or deploy anything."""

import json
import os
import pty
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_COMMAND = r"""
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'git' and os.environ.get('PAGER_LOG'):
    with open(os.environ['PAGER_LOG'], 'a') as pager:
        pager.write(os.environ.get('GIT_PAGER', '') + '\n')
with open(os.environ['SCRIPT_CALLS'], 'a') as log:
    log.write(json.dumps([name, *args]) + '\n')
if name == 'docker':
    if args[0] == 'inspect':
        print('healthy')
    elif args[0] == 'compose' and args[-2:] == ['ps', '-q']:
        print('sample-container')
    sys.exit(0)
if args[:1] == ['-C']:
    args = args[2:]
if args[:2] == ['branch', '--show-current']:
    print('main')
elif args[:2] == ['tag', '-l']:
    print('v1.2.3')
elif args[:2] == ['merge-base', '--is-ancestor'] and os.environ.get('UNTAGGED_DEPLOY'):
    sys.exit(1)
elif args == ['describe', '--exact-match', '--tags', 'HEAD']:
    if os.environ.get('UNTAGGED_DEPLOY'):
        sys.exit(1)
    print('v1.2.3')
elif args == ['rev-parse', 'HEAD']:
    print('old-head' if os.environ.get('ALREADY_RELEASED') == '1' else 'new-head')
elif args[:2] == ['rev-list', '-n1']:
    print('old-head')
elif args[:3] == ['rev-parse', '-q', '--verify']:
    tag = args[-1].removeprefix('refs/tags/')
    if tag not in ('v1.2.2', 'v1.2.3') and not Path(os.environ['CREATED_TAG']).exists():
        sys.exit(1)
elif args[:2] == ['tag', '-a']:
    Path(os.environ['CREATED_TAG']).write_text(args[2])
"""


@pytest.fixture
def sandbox(tmp_path):
    checkout = tmp_path / "dev checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    for name in ("deploy.sh", "release.sh", "notify.sh", "release-page.sh"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    gate = scripts / "check.sh"
    gate.write_text('#!/usr/bin/env bash\nexit "${GATE_EXIT:-0}"\n')
    gate.chmod(0o755)
    app = tmp_path / "apps" / "avn-analytics"
    (app / "src" / ".git").mkdir(parents=True)
    (app / "config").mkdir()
    for name in (".env", "compose.override.yaml"):
        (app / "config" / name).touch()
    (app / ".deployed").write_text("v1.2.3\n")
    (app / ".previous").write_text("v1.2.2\n")
    binaries = tmp_path / "fake bin"
    binaries.mkdir()
    for name in ("git", "docker"):
        command = binaries / name
        command.write_text(f"#!{sys.executable}\n" + FAKE_COMMAND)
        command.chmod(0o755)
    # No test may reach a real host: tests of the SSH path replace this with their own.
    refuse = binaries / "ssh"
    refuse.write_text('#!/bin/bash\necho "test tried to use real ssh" >&2\nexit 99\n')
    refuse.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    environment = {
        # The owner's deploy settings stay out: with them these scripts act on a real server.
        **{k: v for k, v in os.environ.items() if not k.startswith(("AVN_DEPLOY", "AVNS_"))},
        "AVN_DEPLOY_SSH": "",
        "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
        "AVNS_APPS_ROOT": str(app.parent),
        "SCRIPT_CALLS": str(calls),
        "CREATED_TAG": str(tmp_path / "created-tag"),
    }
    return checkout, environment, calls


def run_script(sandbox, script, args=(), answer="y", **overrides):
    checkout, environment, calls = sandbox
    master, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            ["bash", str(checkout / "scripts" / script), *args],
            cwd=checkout,
            env={**environment, **overrides},
            stdin=terminal if answer is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if answer is not None:
            os.write(master, (answer + "\n").encode())
        try:
            output, _ = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            pytest.fail("script did not finish with a single answer")
    finally:
        os.close(master)
        os.close(terminal)
    recorded = [json.loads(line) for line in calls.read_text().splitlines()]
    return process.returncode, output, recorded


def mutations(calls):
    return [
        call
        for call in calls
        if call[0] == "docker"
        or (call[0] == "git" and (call[1:3] == ["tag", "-a"] or call[1] == "push"))
    ]


@pytest.mark.parametrize("already", ["0", "1"])
def test_combined_deploy_asks_once_and_deploys_the_exact_release(sandbox, already):
    code, output, calls = run_script(sandbox, "deploy.sh", ("--release",), ALREADY_RELEASED=already)
    assert code == 0, output
    assert output.count("[y/N]") == 1
    target = "v1.2.3" if already == "1" else "v1.2.4"
    if already == "0":
        assert "push main + tag, and deploy v1.2.4 to the live server?" in output
    assert f"deployed {target}, healthy" in output
    assert any(call[-4:] == ["checkout", "--quiet", "--detach", target] for call in calls)
    pushes = [call for call in calls if call[:2] == ["git", "push"]]
    assert pushes == ([] if already == "1" else [["git", "push", "origin", "main", target]])


@pytest.mark.parametrize("already", ["0", "1"])
def test_declining_combined_deploy_does_not_publish_or_change_containers(sandbox, already):
    code, output, calls = run_script(
        sandbox, "deploy.sh", ("--release",), answer="n", ALREADY_RELEASED=already
    )
    assert code != 0
    assert output.count("[y/N]") == 1
    assert not mutations(calls)


@pytest.mark.parametrize("args", [("v1.2.3",), ("--rollback",)])
def test_standalone_deploy_and_rollback_keep_one_confirmation(sandbox, args):
    code, output, _ = run_script(sandbox, "deploy.sh", args)
    assert code == 0, output
    assert output.count("[y/N]") == 1


def test_noninteractive_combined_deploy_requires_explicit_yes(sandbox):
    code, output, calls = run_script(sandbox, "deploy.sh", ("--release",), answer=None)
    assert code != 0
    assert "needs a terminal to confirm" in output
    assert not mutations(calls)
    code, output, _ = run_script(sandbox, "deploy.sh", ("--release", "--yes"), answer=None)
    assert code == 0, output
    assert "[y/N]" not in output


def test_failed_release_checks_prevent_publish_and_deploy(sandbox):
    code, output, calls = run_script(sandbox, "deploy.sh", ("--release",), GATE_EXIT="1")
    assert code != 0
    assert "[y/N]" not in output
    assert not mutations(calls)


def test_remote_release_targets_the_configured_host_and_exact_tag(sandbox):
    checkout, env, _ = sandbox
    ssh = Path(env["PATH"].split(os.pathsep)[0]) / "ssh"
    ssh.write_text(
        '#!/bin/bash\nprintf "%s\\n" "${@: -2:1}" >> "$SSH_HOSTS"\nexec bash -c "${@: -1}"\n'
    )
    ssh.chmod(0o755)
    hosts = checkout / "hosts"
    code, output, calls = run_script(
        sandbox,
        "deploy.sh",
        ("--release", "--yes"),
        answer=None,
        AVN_DEPLOY_SSH="test-target",
        AVN_DEPLOY_REMOTE_ROOT=env["AVNS_APPS_ROOT"],
        AVNS_APPS_ROOT="/missing-local-install",
        SSH_HOSTS=str(hosts),
    )
    assert code == 0, output
    assert hosts.read_text().splitlines() == ["test-target", "test-target"]
    assert ["docker", "info"] in calls
    assert "deployed v1.2.4, healthy" in output


def test_previous_release_records_the_checkout_for_an_untagged_install(sandbox):
    _, env, _ = sandbox
    app = Path(env["AVNS_APPS_ROOT"]) / "avn-analytics"
    (app / ".deployed").write_text("new-head Initial setup by commit\n")
    code, output, _ = run_script(sandbox, "deploy.sh", ("v1.2.3",), UNTAGGED_DEPLOY="1")
    assert code == 0, output
    assert (app / ".previous").read_text().strip() == "new-head"


def test_implicit_deploy_cannot_replace_a_newer_checkout_with_an_older_tag(sandbox):
    code, output, calls = run_script(sandbox, "deploy.sh", UNTAGGED_DEPLOY="1")
    assert code != 0
    assert "does not include the deployed checkout" in output
    assert not mutations(calls)


def test_remote_deploy_sends_one_alert_from_the_dev_machine(sandbox):
    checkout, env, _ = sandbox
    binaries = Path(env["PATH"].split(os.pathsep)[0])
    ssh = binaries / "ssh"
    ssh.write_text('#!/bin/bash\nexec bash -c "${@: -1}"\n')
    ssh.chmod(0o755)
    alerts = checkout / "alerts"
    curl = binaries / "curl"
    curl.write_text('#!/bin/bash\n{ cat; printf "args %s\\n" "$*"; } >> "$ALERTS"\n')
    curl.chmod(0o755)
    code, output, _ = run_script(
        sandbox,
        "deploy.sh",
        ("--yes", "v1.2.3"),
        answer=None,
        AVN_DEPLOY_SSH="test-target",
        AVN_DEPLOY_REMOTE_ROOT=env["AVNS_APPS_ROOT"],
        AVNS_APPS_ROOT="/missing-local-install",
        NTFY_URL="https://alerts.invalid/topic",
        NTFY_TOKEN="test-token",
        ALERTS=str(alerts),
    )
    assert code == 0, output
    sent = alerts.read_text()
    assert sent.count("args ") == 1  # the host copy runs with AVN_NOTIFY=0
    assert "Title: AVN Analytics v1.2.3 deployed" in sent
    assert "Authorization: Bearer test-token" in sent
    assert "test-token" not in sent.split("args ")[1]  # never on the command line


def test_the_owners_deploy_settings_never_reach_these_scripts(monkeypatch, request):
    monkeypatch.setenv("AVN_DEPLOY_SSH", "live-server")
    monkeypatch.setenv("AVN_DEPLOY_REMOTE_ROOT", "/srv/live")
    checkout, environment, _ = request.getfixturevalue("sandbox")
    assert environment["AVN_DEPLOY_SSH"] == "" and "AVN_DEPLOY_REMOTE_ROOT" not in environment


def test_the_gate_drops_the_deploy_settings_before_testing():
    gate = (ROOT / "scripts" / "check.sh").read_text()
    cleared = gate.index("unset AVN_DEPLOY_SSH AVN_DEPLOY_REMOTE_ROOT AVNS_APPS_ROOT")
    assert cleared < gate.index("pytest -q")


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def real_repos(tmp_path):
    """A bare origin, a checkout that has main, and a second worktree on a feature branch."""
    origin, main = tmp_path / "origin.git", tmp_path / "main tree"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(main))
    for key, value in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(main, "config", key, value)
    (main / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "release.sh", main / "scripts" / "release.sh")
    (main / "scripts" / "check.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
    for name in ("release.sh", "check.sh"):
        (main / "scripts" / name).chmod(0o755)
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "first")
    _git(main, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    _git(main, "push", "-q", "origin", "main", "v0.1.0")
    feature = tmp_path / "feature tree"
    _git(main, "worktree", "add", "-q", "-b", "feat/x", str(feature))
    (feature / "new.txt").write_text("work\n")
    _git(feature, "add", ".")
    _git(feature, "commit", "-qm", "work")
    return origin, main, feature


def _release_from(feature):
    return subprocess.run(
        ["bash", "scripts/release.sh", "--yes"],
        cwd=feature,
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "GIT_DIR"},
    )


def test_release_from_a_branch_fast_forwards_main_held_by_another_worktree(real_repos):
    origin, main, feature = real_repos
    result = _release_from(feature)
    assert result.returncode == 0, result.stdout + result.stderr
    head = _git(feature, "rev-parse", "HEAD")
    assert _git(main, "rev-parse", "main") == head
    assert (main / "new.txt").exists()  # the checkout that has main was updated too
    assert _git(origin, "rev-parse", "main") == head
    assert _git(origin, "rev-parse", "v0.1.1^{commit}") == head


def test_release_from_a_branch_that_is_behind_main_changes_nothing(real_repos):
    origin, main, feature = real_repos
    (main / "other.txt").write_text("x\n")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "main moved on")
    _git(main, "push", "-q", "origin", "main")
    before = _git(origin, "rev-parse", "main")
    result = _release_from(feature)
    assert result.returncode != 0
    assert "not ahead of main" in result.stderr
    assert _git(origin, "rev-parse", "main") == before
    assert _git(origin, "tag", "-l", "v0.1.1") == ""


def test_release_from_a_branch_refuses_a_dirty_main_checkout(real_repos):
    origin, main, feature = real_repos
    (main / "scratch.txt").write_text("unsaved\n")
    result = _release_from(feature)
    assert result.returncode != 0
    assert "is not clean" in result.stderr
    assert _git(origin, "tag", "-l", "v0.1.1") == ""


def test_deploy_never_waits_on_a_pager(sandbox, tmp_path):
    """A host without `less` made `git log` fail and stopped a real deploy (v0.6.3)."""
    log = tmp_path / "pager.txt"
    code, output, _ = run_script(
        sandbox, "deploy.sh", ("v1.2.3",), PAGER_LOG=str(log), GIT_PAGER="less"
    )
    assert code == 0, output
    assert set(log.read_text().split()) == {"cat"}
