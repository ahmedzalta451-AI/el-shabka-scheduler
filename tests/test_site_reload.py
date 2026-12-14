"""The collector used to keep running the site code it checked out at the start of a 2.5-hour run.

A fix pushed at 22:11 was invisible to the run that started at 22:00, and two fixtures sat with no
result until someone noticed. What is pinned here is the replacement: when the checkout's Python
moves, the loop pulls and re-executes itself; commits that only touch data never restart it; a dirty
checkout is left alone; and the same code is never re-executed twice.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
COLLECT = os.path.join(TOOLS, "collect.py")


def git(path, *args):
    return subprocess.run(["git", "-C", path] + list(args), capture_output=True, text=True, check=True)


class ReloadWhenCodeMoves(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reload-")
        origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", origin], check=True)
        self.site = os.path.join(self.tmp, "site")
        self.dev = os.path.join(self.tmp, "dev")
        for repo in (self.site, self.dev):
            subprocess.run(["git", "clone", "-q", origin, repo], check=True, capture_output=True)
            git(repo, "config", "user.email", "t@t")
            git(repo, "config", "user.name", "t")
        with open(os.path.join(self.dev, "shabka_api.py"), "w", encoding="utf-8") as fh:
            fh.write("# code v1\n")
        with open(os.path.join(self.dev, "data.json"), "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        git(self.dev, "add", ".")
        git(self.dev, "commit", "-qm", "first")
        git(self.dev, "branch", "-M", "main")
        git(self.dev, "push", "-q", "origin", "main")
        git(self.site, "pull", "-q", "origin", "main")
        self.cwd = os.getcwd()
        os.chdir(self.site)
        os.environ.pop("SHABKA_REEXEC_PRINT", None)
        sys.path.insert(0, TOOLS)
        spec = importlib.util.spec_from_file_location("collect", COLLECT)
        self.mod = importlib.util.module_from_spec(spec)
        sys.modules["collect"] = self.mod
        spec.loader.exec_module(self.mod)
        self.execs = []
        self.mod.os.execv = self._no_exec

    def tearDown(self):
        os.chdir(self.cwd)
        os.environ.pop("SHABKA_REEXEC_PRINT", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _no_exec(self, exe, argv):
        self.execs.append(argv)
        raise AssertionError("exec was not expected here")

    def _exec_and_stop(self, exe, argv):
        self.execs.append(argv)
        raise SystemExit(0)

    def push(self, name, text, msg):
        with open(os.path.join(self.dev, name), "w", encoding="utf-8") as fh:
            fh.write(text)
        git(self.dev, "add", ".")
        git(self.dev, "commit", "-qm", msg)
        git(self.dev, "push", "-q", "origin", "main")

    def test_up_to_date_does_nothing(self):
        self.assertFalse(self.mod.reload_site(900))
        self.assertEqual(self.execs, [])

    def test_data_only_commit_does_not_restart(self):
        self.push("data.json", '{"n": 2}\n', "a result landed")
        self.assertFalse(self.mod.reload_site(900))
        self.assertEqual(self.execs, [])

    def test_code_commit_pulls_and_reexecs(self):
        self.push("shabka_api.py", "# code v2\n", "fix the matcher")
        self.mod.os.execv = self._exec_and_stop
        with self.assertRaises(SystemExit):
            self.mod.reload_site(900)
        self.assertEqual(self.execs[0][-2:], ["loop", "900"])
        self.assertTrue(os.environ.get("SHABKA_REEXEC_PRINT"))
        self.assertEqual(git(self.site, "rev-parse", "HEAD").stdout.strip(),
                         git(self.site, "rev-parse", "origin/main").stdout.strip())

    def test_same_code_never_reexecs_twice(self):
        self.push("shabka_api.py", "# code v2\n", "fix the matcher")
        self.mod.os.execv = self._exec_and_stop
        with self.assertRaises(SystemExit):
            self.mod.reload_site(900)
        calls = len(self.execs)
        self.assertFalse(self.mod.reload_site(900))
        self.assertEqual(len(self.execs), calls)

    def test_dirty_checkout_is_left_alone(self):
        self.push("shabka_api.py", "# code v2\n", "fix the matcher")
        with open(os.path.join(self.site, "shabka_api.py"), "a", encoding="utf-8") as fh:
            fh.write("# local edit\n")
        self.assertFalse(self.mod.reload_site(900))
        self.assertEqual(self.execs, [])

    def test_waits_for_a_running_lab_pass(self):
        self.push("shabka_api.py", "# code v2\n", "fix the matcher")
        thread = threading.Thread(target=lambda: time.sleep(0.6), daemon=True)
        self.mod.lab_run._running[0] = thread
        thread.start()
        self.assertFalse(self.mod.reload_site(900))
        self.assertEqual(self.execs, [])
        thread.join()
        self.assertFalse(self.mod.lab_run.busy())


if __name__ == "__main__":
    unittest.main()
