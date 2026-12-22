"""The copies of landed commits that the installed `qk` runs from (queuekeeper.copies, vocaro/queuekeeper#179)."""
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from host_isolation import stretched
from queuekeeper import copies, disk, merge_queue, offload_host, resources, restartable


def git(where, *words):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", *words],
                          capture_output=True, text=True, check=True).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(self.writable)
        self.pins = self.base / "pins"
        self.enterContext(patch.dict(os.environ, {offload_host.PINS_DIRECTORY: str(self.pins)}))
        for name in (copies.ROOT, copies.COPY, copies.INSTALLED): os.environ.pop(name, None)
        # A copy's own pruning is started apart, where no test could wait for it.
        self.pruned = self.enterContext(patch.object(copies, "prune_later"))
        self.checkout = self.base / "queuekeeper"
        for name in ("bin/qk", "scripts/qk", "pyproject.toml", "queuekeeper-workspace.json", "tools/install-checkout.py",
                     "tools/checkout-imports.py"):
            (self.checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.checkout / name)
        shutil.copytree(ROOT / "src/python", self.checkout / "src/python", ignore=shutil.ignore_patterns("__pycache__"))
        # The commands started below need the same pruning stand-in as this process. Otherwise
        # their detached pruner can recreate pins while TemporaryDirectory removes the fixture.
        with (self.checkout / "src/python/queuekeeper/copies.py").open("a") as source:
            source.write("\ndef prune_later(copy, checkout):\n    pass\n")
        # --version prints the checkout it runs from, and the two variables it hands on.
        main = self.checkout / "src/python/queuekeeper/cli.py"
        main.write_text("import os\nfrom pathlib import Path\ndef main(words=None):\n"
                        "    print(Path(__file__).resolve().parents[3], os.environ.get('QUEUEKEEPER_ROOT'), "
                        "os.environ.get('QUEUEKEEPER_COPY'), os.environ.get('QUEUEKEEPER_INSTALLED'))\n    return 0\n")
        (self.checkout / "src/python/queuekeeper/merge_queue.py").write_text("")
        (self.checkout / ".gitignore").write_text("__pycache__/\n")
        git(self.checkout, "init", "-q", "-b", "main")
        # A detached Git repack can still be writing .git/objects when the fixture is removed.
        git(self.checkout, "config", "maintenance.auto", "false")
        self.first = self.land("first")

    def writable(self):
        subprocess.run(["chmod", "-R", "u+w", str(self.base)])

    def land(self, message, **files):
        for name, text in files.items(): (self.checkout / name.replace("__", "/")).write_text(text)
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-q", "--allow-empty", "-m", message)
        commit = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "update-ref", copies.MAIN, commit)
        return commit

    def copy(self, commit):
        return self.pins / "queuekeeper" / commit / "queuekeeper"

    def broken(self):
        path = self.checkout / "src/python/queuekeeper/merge_queue.py"
        path.write_text("raise ImportError('no such thing')\n")
        commit = self.land("broken")
        path.write_text("")
        return commit


class Newest(Fixture):
    def test_the_copy_is_a_whole_checkout_of_origin_main_whatever_the_checkout_holds(self):
        second = self.land("second")
        git(self.checkout, "reset", "-q", "--hard", self.first)
        (self.checkout / "bin/qk").write_text("an edit in progress")
        found = copies.newest(self.checkout)
        self.assertEqual(found, self.copy(second))
        self.assertEqual(git(found, "rev-parse", "HEAD"), second)
        self.assertEqual((found / "bin/qk").read_bytes(), (ROOT / "bin/qk").read_bytes())
        self.assertFalse(os.stat(found / "bin/qk").st_mode & 0o222)
        self.assertEqual(copies.linked(self.checkout), found)
        self.assertTrue(copies.is_copy(found))
        self.assertFalse(copies.is_copy(self.checkout))

    def test_a_landing_makes_a_new_copy_and_leaves_the_one_before(self):
        first = copies.newest(self.checkout)
        second = self.land("second")
        self.assertEqual(copies.newest(self.checkout), self.copy(second))
        self.assertTrue(copies.usable(first))
        with patch.object(copies, "make") as make:
            self.assertEqual(copies.newest(self.checkout), self.copy(second))
        make.assert_not_called()

    def test_origin_main_is_read_from_packed_refs_too(self):
        git(self.checkout, "pack-refs", "--all")
        self.assertEqual(copies.landed(self.checkout), self.first)

    def test_a_commit_that_does_not_import_is_passed_over_and_tried_once(self):
        before, said = copies.newest(self.checkout), []
        broken = self.broken()
        self.assertEqual(copies.newest(self.checkout, said.append), before)
        self.assertIn("no such thing", said[0])
        self.assertEqual(copies.linked(self.checkout), before)
        with patch.object(copies, "imports") as imports:
            self.assertEqual(copies.newest(self.checkout, said.append), before)
        imports.assert_not_called()
        self.assertEqual(len(said), 1)
        fixed = self.land("fixed")
        self.assertNotEqual(fixed, broken)
        self.assertEqual(copies.newest(self.checkout), self.copy(fixed))

    def test_an_import_that_takes_too_long_is_tried_again(self):
        with patch.object(copies, "imports", side_effect=subprocess.TimeoutExpired("python", 1)):
            self.assertIsNone(copies.newest(self.checkout, lambda words: None))
        self.assertEqual(copies.newest(self.checkout), self.copy(self.first))

    def test_the_copy_before_is_used_while_another_process_makes_the_new_one(self):
        before = copies.newest(self.checkout)
        self.land("second")
        with (self.pins / "queuekeeper/choosing").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(copies.newest(self.checkout), before)

    def test_only_a_main_checkout_on_main_has_copies(self):
        tree = self.base / "tree"
        git(self.checkout, "worktree", "add", "-q", "-b", "work", str(tree))
        self.assertIsNone(copies.newest(tree))
        git(self.checkout, "checkout", "-q", "--detach")
        self.assertIsNone(copies.newest(self.checkout))
        git(self.checkout, "checkout", "-q", "-b", "other")
        self.assertIsNone(copies.newest(self.checkout))
        git(self.checkout, "checkout", "-q", "main")
        git(self.checkout, "update-ref", "-d", copies.MAIN)
        self.assertIsNone(copies.newest(self.checkout))

    def test_pruning_takes_only_old_copies_no_process_uses(self):
        made = [copies.newest(self.checkout)]
        for message in ("second", "third", "fourth"):
            self.land(message)
            made.append(copies.newest(self.checkout))
        old = time.time() - (copies.KEEP_DAYS + 1) * 24 * 60 * 60
        for copy in (made[0], made[1], made[3]):
            os.utime(copy.parent.with_name(f"{copy.parent.name}.ready"), (old, old))
        process = disk.Process(1, "python", "/", (), f"python3 {made[1]}/bin/qk land", 0)
        # The first is old and unused; the second is used, the third recent and the fourth the newest.
        self.assertEqual(copies.prune(self.checkout, processes=[process]), [made[0]])
        self.assertEqual([copies.usable(copy) for copy in made], [False, True, True, True])


class Started(Fixture):
    """bin/qk as the installed command starts it."""

    def qk(self, home, where=None, script="bin/qk", **variables):
        # Cleanup makes the pinned tree writable. A detached pruner still importing from it must not recreate
        # removed folders with late bytecode writes (observed while verifying #76).
        environment = host_isolation.reduced(os.environ,
                                            **{"PYTHONDONTWRITEBYTECODE": "1", **variables})
        done = subprocess.run([sys.executable, str(home / script), "--version"], env=environment, cwd=where or self.base,
                              capture_output=True, text=True, timeout=stretched(120))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.split()

    def test_the_installed_command_hands_over_to_the_newest_copy_and_names_it(self):
        copy = str(self.copy(self.first))
        self.assertEqual(self.qk(self.checkout, QUEUEKEEPER_INSTALLED="1"), [copy, copy, copy, "None"])
        second = str(self.copy(self.land("second")))
        self.assertEqual(self.qk(Path(copy), QUEUEKEEPER_INSTALLED="1"), [second, second, second, "None"])

    def test_a_command_started_from_a_copy_keeps_to_it(self):
        copy = str(copies.newest(self.checkout))
        newer = copies.newest(self.checkout) if self.land("second") else None
        self.assertNotEqual(str(newer), copy)
        self.assertEqual(self.qk(newer, QUEUEKEEPER_INSTALLED="1", QUEUEKEEPER_ROOT=copy, QUEUEKEEPER_COPY=copy),
                         [copy, copy, copy, "None"])
        self.assertEqual(self.qk(Path(copy), QUEUEKEEPER_ROOT=copy, QUEUEKEEPER_COPY=copy), [copy, copy, copy, "None"])
        # One that has gone is not kept to.
        gone = str(self.base / "gone")
        self.assertEqual(self.qk(newer, QUEUEKEEPER_INSTALLED="1", QUEUEKEEPER_ROOT=gone, QUEUEKEEPER_COPY=gone)[0],
                         str(newer))

    def test_a_root_a_person_or_a_worker_names_stands(self):
        copy = str(copies.newest(self.checkout))
        for variables in ({}, {"QUEUEKEEPER_COPY": copy}):
            with self.subTest(variables=variables):
                self.assertEqual(self.qk(Path(copy), QUEUEKEEPER_INSTALLED="1", QUEUEKEEPER_ROOT=str(self.checkout),
                                         **variables)[:2], [str(self.checkout)] * 2)

    def test_a_checkouts_own_command_runs_that_checkout(self):
        copy = str(copies.newest(self.checkout))
        for script in ("bin/qk", "scripts/qk"):
            with self.subTest(script=script):
                self.assertEqual(self.qk(self.checkout, script=script, QUEUEKEEPER_ROOT=copy, QUEUEKEEPER_COPY=copy),
                                 [str(self.checkout), "None", "None", "None"])
                self.assertEqual(self.qk(self.checkout, script=script), [str(self.checkout), "None", "None", "None"])
                self.assertEqual(self.qk(self.checkout, script=script, QUEUEKEEPER_ROOT=copy)[0], copy)
        # A copy's own launcher keeps naming the copy, which a project's hooks ask for.
        self.assertEqual(self.qk(Path(copy), script="scripts/qk", QUEUEKEEPER_ROOT=copy, QUEUEKEEPER_COPY=copy)[:3],
                         [copy] * 3)

    def test_a_copy_that_cannot_be_chosen_leaves_the_command_running(self):
        (self.base / "file").write_text("")
        done = self.qk(self.checkout, QUEUEKEEPER_INSTALLED="1", **{offload_host.PINS_DIRECTORY: str(self.base / "file")})
        self.assertEqual(done, [str(self.checkout), "None", "None", "None"])

    def test_a_projects_launcher_starts_in_the_landed_copy_before_importing_shared_code(self):
        home = self.base / "home"
        (home / "Development").mkdir(parents=True)
        (home / "Development/queuekeeper").symlink_to(self.checkout)
        project = self.base / "project"
        (project / "scripts").mkdir(parents=True)
        shutil.copy(ROOT / "scripts/qk", project / "scripts/qk")
        copy = str(copies.newest(self.checkout))
        (self.checkout / "src/python/queuekeeper/cli.py").write_text("this is not Python")
        self.assertEqual(self.qk(project, script="scripts/qk", HOME=str(home)), [copy, copy, copy, "None"])
        self.assertEqual(self.qk(project, script="scripts/qk", HOME=str(home), QUEUEKEEPER_ROOT=copy),
                         [copy, copy, "None", "None"])

    def test_the_installed_script_starts_in_the_copy_and_falls_back_to_the_checkout(self):
        home = self.base / "home"
        (home / ".local/bin").mkdir(parents=True)
        environment = host_isolation.reduced(HOME=str(home), PYTHONUSERBASE=str(home / "base"),
                                             PATH=f"{home}/.local/bin:/usr/bin:/bin", HEAVY_SLOT_DIR=str(home / "slots"),
                                             **{offload_host.PINS_DIRECTORY: str(self.pins)})
        def run(*words):
            done = subprocess.run(words, env=environment, cwd=self.base, capture_output=True, text=True,
                                  timeout=stretched(120))
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout
        run(sys.executable, str(self.checkout / "tools/install-checkout.py"))
        copy, command = self.copy(self.first), str(home / ".local/bin/qk")
        self.assertTrue(copies.usable(copy))
        written = (home / ".local/bin/qk").read_text()
        # An edit, or a commit that does not import, in the checkout reaches no command.
        broken = self.checkout / "src/python/queuekeeper/cli.py"
        held = broken.read_text()
        broken.write_text("this is not Python")
        self.assertEqual(run(command, "--version").split()[0], str(copy))
        broken.write_text(held)
        # Run from the copy, the script installs the same: the checkout the copy is of.
        run(sys.executable, str(copy / "tools/install-checkout.py"))
        self.assertEqual((home / ".local/bin/qk").read_text(), written)
        self.assertNotIn(str(copy), next((home / "base").rglob("queuekeeper.pth")).read_text())
        # With the copies gone it starts in the checkout, which makes one again; off main it runs the checkout.
        (self.pins / "queuekeeper/current").unlink()
        self.assertEqual(run(command, "--version").split()[0], str(copy))
        git(self.checkout, "checkout", "-q", "--detach")
        self.assertEqual(run(command, "--version").split()[0], str(self.checkout))

    def test_package_imports_hold_a_landed_copy_until_the_interpreter_exits(self):
        home = self.base / "home"
        (home / ".local/bin").mkdir(parents=True)
        environment = host_isolation.reduced(HOME=str(home), PYTHONUSERBASE=str(home / "base"),
                                             PATH=f"{home}/.local/bin:/usr/bin:/bin", HEAVY_SLOT_DIR=str(home / "slots"),
                                             **{offload_host.PINS_DIRECTORY: str(self.pins)})
        plugin = "plugins/apple/src/queuekeeper_apple/__init__.py"
        (self.checkout / plugin).parent.mkdir(parents=True)
        (self.checkout / plugin).write_text("VALUE = 'first'\n")
        first = self.land("plugin")
        installer = [sys.executable, str(self.checkout / "tools/install-checkout.py"), "--imports-only"]
        installed = subprocess.run(installer,
                                   env=environment, cwd=self.base, capture_output=True, text=True,
                                   timeout=stretched(120))
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertFalse((home / ".local/bin/qk").exists())
        checked = subprocess.run([*installer, "--check"], env=environment, cwd=self.base, capture_output=True,
                                 text=True, timeout=stretched(30))
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        copy = self.copy(first)
        # The core and plugin come from the same copy, including an import deferred until after a new landing.
        script = ("from queuekeeper import cli; print(cli.__file__, flush=True); input(); "
                  "import queuekeeper_apple; print(queuekeeper_apple.VALUE, flush=True)")
        with subprocess.Popen([sys.executable, "-c", script], env=environment, cwd=self.base, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as running:
            try:
                came = running.stdout.readline().strip()
                self.assertEqual(came, str(copy / "src/python/queuekeeper/cli.py"),
                                 running.stderr.read() if not came else "")
                (self.checkout / plugin).write_text("VALUE = 'second'\n")
                second = self.land("new plugin")
                (self.checkout / "src/python/queuekeeper/cli.py").write_text("this is not Python")
                fresh = subprocess.run([sys.executable, "-c", "import queuekeeper_apple; print(queuekeeper_apple.VALUE)"],
                                       env=environment, cwd=self.base, capture_output=True, text=True,
                                       timeout=stretched(120))
                self.assertEqual(fresh.returncode, 0, fresh.stderr)
                self.assertEqual(fresh.stdout.strip(), "second")
                self.assertEqual(copies.linked(self.checkout), self.copy(second))
                ready = copy.parent.with_name(f"{first}.ready")
                later = time.time() + 10 * 24 * 60 * 60
                newest = self.copy(second)
                self.assertFalse(offload_host.remove_pin(newest, newest.parent.with_name(f"{second}.ready"),
                                                         self.checkout, now=later))
                self.assertFalse(offload_host.remove_pin(copy, ready, self.checkout, now=later))
                output, errors = running.communicate("\n", timeout=stretched(30))
                self.assertEqual(running.returncode, 0, errors)
                self.assertEqual(output.strip(), "first")
                self.assertTrue(offload_host.remove_pin(copy, ready, self.checkout, now=later))
                # The fallback does not override a project's explicit import path, and a failed new
                # landing never causes Python to import mutable shared-checkout code.
                explicit = self.base / "explicit"
                (explicit / "queuekeeper_apple").mkdir(parents=True)
                (explicit / "queuekeeper_apple/__init__.py").write_text("VALUE = 'explicit'\n")
                command = [sys.executable, "-c", "import queuekeeper_apple; print(queuekeeper_apple.VALUE)"]
                preferred = subprocess.run(command, env={**environment, "PYTHONPATH": str(explicit)}, cwd=self.base,
                                           capture_output=True, text=True, timeout=stretched(30))
                self.assertEqual(preferred.returncode, 0, preferred.stderr)
                self.assertEqual(preferred.stdout.strip(), "explicit")
                self.broken()
                fallback = subprocess.run(command, env=environment, cwd=self.base, capture_output=True, text=True,
                                          timeout=stretched(120))
                self.assertEqual(fallback.returncode, 0, fallback.stderr)
                self.assertEqual(fallback.stdout.strip(), "second")
                removed = subprocess.run([*installer, "--remove"], env=environment, cwd=self.base,
                                         capture_output=True, text=True, timeout=stretched(30))
                self.assertEqual(removed.returncode, 0, removed.stderr)
                for file in ("queuekeeper.pth", "queuekeeper.start", "_queuekeeper_checkout_imports.py"):
                    self.assertFalse(list((home / "base").rglob(file)))
                # With no validated fallback, a broken origin/main cannot register mutable source.
                copies.link(self.checkout).unlink()
                for arguments in (installer, installer[:-1]):
                    refused = subprocess.run(arguments, env=environment, cwd=self.base, capture_output=True, text=True,
                                             timeout=stretched(30))
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn("no validated landed copy", refused.stderr)
                    self.assertFalse(list((home / "base").rglob("queuekeeper.pth")))
                self.assertFalse((home / ".local/bin/qk").exists())
            finally:
                if running.poll() is None: running.kill()


class Elsewhere(Fixture):
    def test_the_choice_is_told_from_a_persons(self):
        self.assertEqual(copies.chosen({copies.ROOT: "/a", copies.COPY: "/a"}), "/a")
        self.assertIsNone(copies.explicit({copies.ROOT: "/a", copies.COPY: "/a"}))
        self.assertEqual(copies.explicit({copies.ROOT: "/b", copies.COPY: "/a"}), "/b")
        self.assertEqual(copies.without({copies.ROOT: "/a", copies.COPY: "/a", "X": "1"}), {"X": "1"})
        self.assertEqual(copies.without({copies.ROOT: "/b", copies.COPY: "/a"}), {copies.ROOT: "/b"})

    def test_a_queues_rounds_and_worker_inherit_no_choice_and_keep_a_persons(self):
        with patch.dict(os.environ, {copies.ROOT: "/a", copies.COPY: "/a"}):
            self.assertNotIn(copies.ROOT, merge_queue.environment())
        with patch.dict(os.environ, {copies.ROOT: "/b", copies.COPY: "/a"}):
            self.assertEqual(merge_queue.environment()[copies.ROOT], "/b")

    def test_a_queues_worker_inherits_no_agent_session_so_its_lanes_are_the_queues(self):
        session = {variable: "session-1" for variable in resources.AGENT_SESSION_VARIABLES}
        with patch.dict(os.environ, session):
            self.assertTrue(resources.coding_agent())
            kept = merge_queue.environment()
        self.assertFalse(set(kept) & resources.AGENT_SESSION_VARIABLES)
        self.assertEqual(resources.coding_agent(kept), {})

    def test_a_worker_lanes_origin_names_the_merge_queue_and_a_plain_run_does_not(self):
        worker = types.SimpleNamespace(round_label="round R1 (entries 4, 5)")
        lane = {resources.QUEUE_ROUND: merge_queue.Worker.round_variable(worker)[resources.QUEUE_ROUND]}
        with patch.dict(os.environ, lane):
            origin = resources.work_origin()
        self.assertEqual(origin["queue"], "round R1 (entries 4, 5)")
        self.assertTrue(resources.whence(origin).startswith("the merge queue, round R1 (entries 4, 5), "))
        self.assertEqual(resources.clean_origin({"queue": "x" * 999})["queue"], "x" * resources.ORIGIN_LIMIT)
        self.assertEqual(merge_queue.Worker.round_variable(types.SimpleNamespace()), {})
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(resources.QUEUE_ROUND, None)
            plain = resources.work_origin()
        self.assertNotIn("queue", plain or {})
        self.assertNotIn("merge queue", resources.whence(plain) or "")
        self.assertEqual(resources.whence({"queue": "round R (entries 1)", "mac": "m"}),
                         "the merge queue, round R (entries 1), mac m")
        with patch.dict(os.environ, lane):
            self.assertNotIn(resources.QUEUE_ROUND, merge_queue.environment())
        self.assertEqual(offload_host.origin_of({"queue": "round R (entries 1)"}), {"queue": "round R (entries 1)"})

    def test_a_process_of_a_copy_restarts_when_the_newest_copy_changes(self):
        copy = copies.newest(self.checkout)
        self.assertEqual(restartable.head(copy), self.first)
        second = self.land("second")
        self.assertEqual(restartable.head(copy), self.first)  # not before its copy is made
        copies.newest(self.checkout)
        self.assertEqual(restartable.head(copy), second)

    def test_a_restart_chooses_its_copy_again(self):
        for variables, installed in (({copies.ROOT: "/a", copies.COPY: "/a"}, "1"), ({copies.ROOT: "/b"}, None)):
            with self.subTest(variables=variables), patch.dict(os.environ, variables), \
                    patch.object(os, "execve") as execve:
                restartable.restart(lambda words: None)
                given = execve.call_args.args[2]
                self.assertEqual(given.get(copies.INSTALLED), installed)
                self.assertEqual(given.get(copies.ROOT), variables[copies.ROOT] if installed is None else None)


if __name__ == "__main__":
    unittest.main()
