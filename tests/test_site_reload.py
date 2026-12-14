# -*- coding: utf-8 -*-
"""The collector used to keep running the site code it checked out at the start of a 2.5-hour run.

A fix pushed at 22:11 was invisible to the run that started at 22:00, and two fixtures sat with no
result until someone noticed. These tests pin the behaviour that replaces it: re-exec when the
checkout's Python has moved, ignore commits that only touch data, and never turn a bad checkout
into a restart loop.
"""
import importlib.util
import os
import subprocess
import sys

import pytest

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
COLLECT = os.path.join(TOOLS, "collect.py")


def git(path, *args):
    return subprocess.run(["git", "-C", path] + list(args), capture_output=True, text=True, check=True)


@pytest.fixture()
def repos(tmp_path, monkeypatch):
    """A bare origin with a site clone (the collector's cwd) and a dev clone to push from."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    site, dev = tmp_path / "site", tmp_path / "dev"
    subprocess.run(["git", "clone", "-q", str(origin), str(site)], check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True, capture_output=True)
    for repo in (site, dev):
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
    (dev / "shabka_api.py").write_text("# code v1\n")
    (dev / "data.json").write_text("{}\n")
    git(dev, "add", ".")
    git(dev, "commit", "-qm", "first")
    git(dev, "branch", "-M", "main")
    git(dev, "push", "-q", "origin", "main")
    git(site, "pull", "-q", "origin", "main")
    monkeypatch.chdir(site)
    monkeypatch.delenv("SHABKA_REEXEC_PRINT", raising=False)
    sys.path.insert(0, TOOLS)
    spec = importlib.util.spec_from_file_location("collect", COLLECT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["collect"] = mod
    spec.loader.exec_module(mod)
    execs = []
    mod.os.execv = lambda exe, argv: (execs.append(argv), pytest.fail("exec not expected"))[1]
    return mod, dev, execs


def push(dev, name, text, msg):
    (dev / name).write_text(text)
    git(dev, "add", ".")
    git(dev, "commit", "-qm", msg)
    git(dev, "push", "-q", "origin", "main")


def test_up_to_date_does_nothing(repos):
    mod, dev, execs = repos
    assert mod.reload_site(900) is False
    assert execs == []


def test_data_only_commit_does_not_restart(repos):
    mod, dev, execs = repos
    push(dev, "data.json", '{"n": 2}\n', "a result landed")
    assert mod.reload_site(900) is False
    assert execs == []


def test_code_commit_pulls_and_reexecs(repos):
    mod, dev, execs = repos
    push(dev, "shabka_api.py", "# code v2\n", "fix the matcher")
    with pytest.raises(SystemExit):
        mod.os.execv = lambda exe, argv: (execs.append(argv), (_ for _ in ()).throw(SystemExit(0)))[1]
        mod.reload_site(900)
    assert execs and execs[0][-2:] == ["loop", "900"]
    assert os.environ.get("SHABKA_REEXEC_PRINT")
    assert git(os.getcwd(), "rev-parse", "HEAD").stdout.strip() == git(os.getcwd(), "rev-parse", "origin/main").stdout.strip()


def test_same_code_never_reexecs_twice(repos):
    mod, dev, execs = repos
    push(dev, "shabka_api.py", "# code v2\n", "fix the matcher")
    with pytest.raises(SystemExit):
        mod.os.execv = lambda exe, argv: (execs.append(argv), (_ for _ in ()).throw(SystemExit(0)))[1]
        mod.reload_site(900)
    calls = len(execs)
    assert mod.reload_site(900) is False
    assert len(execs) == calls


def test_dirty_checkout_is_left_alone(repos):
    mod, dev, execs = repos
    push(dev, "shabka_api.py", "# code v2\n", "fix the matcher")
    with open("shabka_api.py", "a", encoding="utf-8") as fh:
        fh.write("# local edit\n")
    assert mod.reload_site(900) is False
    assert execs == []


def test_waits_for_a_running_lab_pass(repos):
    import threading
    import time
    mod, dev, execs = repos
    push(dev, "shabka_api.py", "# code v2\n", "fix the matcher")
    t = threading.Thread(target=lambda: time.sleep(0.6), daemon=True)
    mod.lab_run._running[0] = t
    t.start()
    assert mod.reload_site(900) is False
    assert execs == []
    t.join()
    assert mod.lab_run.busy() is False
