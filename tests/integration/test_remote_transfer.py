"""RemoteTransferTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). What is sent to another
Mac: the toolkit, snapshots and pushes, and the toolkit checkout there."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, offload_host, plugins, remote, resources
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, git, land, toolkit_clone, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


# Stands in for ssh in front of FAKE_SSH, whose path FAKE_SSH_REAL names: a push's connection to
# receive-pack goes through RELAY, which FAKE_RELAY names. With FAKE_DROP_PROTOCOL, another Mac
# never sees GIT_PROTOCOL, as a stock macOS sshd, which accepts only LANG and LC_*, never passes it.
RELAYING_SSH = """#!/bin/sh
case "$*" in
    *receive-pack*) exec "$FAKE_PYTHON" "$FAKE_RELAY" "$@" ;;
esac
[ -n "$FAKE_DROP_PROTOCOL" ] && unset GIT_PROTOCOL
exec "$FAKE_SSH_REAL" "$@"
"""

# Runs receive-pack in another Mac's home and counts the bytes that reach it, adding a line with
# them to the file FAKE_PASSED names once the push ends. With FAKE_THROTTLE, it passes that many bytes
# each 0.2 s, as a slow link would, after writing its PID and receive-pack's to FAKE_THROTTLED.
# receive-pack runs in a session of its own, as on another Mac, where a push that ends here closes
# its input and sends it no signal. A bounded push stops it by SIGTERM, so it starts with the stop signals at
# their defaults, whatever the suite's runner ignores.
RELAY = """import os, signal, subprocess, sys, time
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(number, signal.SIG_DFL)
arguments = sys.argv[1:]
while arguments[0].startswith("-"):
    arguments = arguments[2:] if arguments[0] in ("-o", "-p", "-i", "-l", "-F", "-J") else arguments[1:]
child = subprocess.Popen(["/bin/sh", "-c", " ".join(arguments[1:])], cwd=os.environ["FAKE_HOME"],
                         env={**os.environ, "HOME": os.environ["FAKE_HOME"]}, stdin=subprocess.PIPE,
                         start_new_session=True)
throttle, passed = int(os.environ.get("FAKE_THROTTLE") or 0), 0
if throttle:
    with open(os.environ["FAKE_THROTTLED"], "w") as marker: marker.write(f"{os.getpid()} {child.pid}\\n")
while True:
    chunk = os.read(0, throttle or 65536)
    if not chunk: break
    try:
        child.stdin.write(chunk)
        child.stdin.flush()
    except BrokenPipeError:
        break
    passed += len(chunk)
    if throttle: time.sleep(0.2)
try: child.stdin.close()
except BrokenPipeError: pass
status = child.wait()
with open(os.environ["FAKE_PASSED"], "a") as counted: counted.write(f"{passed}\\n")
sys.exit(status)
"""

# Runs queuekeeper with the publication of results as the code before historical issue 67 made it, in two
# steps, held between them: once a dispatch has removed .build/queuekeeper/remote/admit, it waits for
# the other to have done so too, up to 10 s, before it renames its own into place.
BARRIER_DRIVER = """import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from queuekeeper import cli, remote
removing = remote.shutil.rmtree
def rmtree(path, *arguments, **options):
    removing(path, *arguments, **options)
    path = Path(path)
    if path.name == "admit" and path.parent.name == "remote":
        mark = Path(os.environ["FAKE_BARRIER"]) / str(os.getpid())
        mark.touch()
        deadline = time.monotonic() + float(os.environ.get("FAKE_BARRIER_LIMIT", "10"))
        while len(list(mark.parent.iterdir())) < 2 and time.monotonic() < deadline: time.sleep(0.05)
remote.shutil.rmtree = rmtree
sys.exit(cli.main(sys.argv[2:]))
"""

# The work each of two concurrent dispatches sends: it marks in the directory it is given that it runs, waits for the
# other's mark, and only then runs its own last argument. So each holds a checkout while the other takes one. Without
# that, one could end before the other claimed, and the other then took the same checkout, the nearest to the commit
# (offload_host.nearest), and left the second one at the commit before (vocaro/queuekeeper#651).
TOGETHER = """import os, sys, time
open(os.path.join(sys.argv[1], str(os.getpid())), "w").close()
deadline = time.monotonic() + float(sys.argv[2])
while len(os.listdir(sys.argv[1])) < 2:
    if time.monotonic() > deadline: sys.exit("the other dispatch's work never ran beside this one's")
    time.sleep(0.05)
exec(sys.argv[3])
"""

# Megabytes enough to tell a push of a commit's whole history from one of what is new, and few
# enough for the suite: random, so that Git cannot compress them.
LARGE = 4 << 20


class RemoteTransferTests(RemoteCase):
    """What is sent to another Mac: the toolkit, snapshots and pushes, and the toolkit checkout there."""

    def test_a_toolkit_origin_naming_a_path_here_is_refused_before_anything_is_sent(self):
        settings = json.loads((self.toolkit / "queuekeeper.json").read_text())
        settings["lanes"] = {"check": {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "minimumTests": 1,
                                       "resource": "heavy"}}
        (self.toolkit / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.toolkit)
        # A clone of a checkout here, as QUEUEKEEPER_ROOT may name: its origin is that checkout's path.
        clone = Path(self.temp.name) / "clone/example-project"
        subprocess.run(["git", "clone", "-q", str(self.toolkit), str(clone)], check=True)
        for url, upstream in [(str(self.toolkit), remote.UPSTREAM), (f"file://{self.toolkit}", remote.UPSTREAM),
                              ("../../example-project", remote.UPSTREAM)]:
            with self.subTest(url=url):
                git(clone, "remote", "set-url", "origin", url)
                with patch.object(remote, "TOOLKIT_ROOT", clone), contextlib.redirect_stdout(StringIO()), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    status = cli.main(["--project", str(clone), "remote", "run", "check"])
                self.assertNotEqual(status, 0)
                said = " ".join(error.getvalue().split())
                self.assertIn(f"origin is {url}, a path on this Mac", said)
                self.assertIn(f"remote set-url origin {upstream}`", said)
                # Nothing reached another Mac, so its shared origin is as it was: never written.
                self.assertFalse((self.home / remote.ROOT / "repositories").exists())
        # A checkout whose own origin is another path, or none, is pointed at the upstream.
        bare = Path(self.temp.name) / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(clone), str(bare)], check=True)
        git(clone, "remote", "set-url", "origin", str(bare))
        with self.assertRaisesRegex(RuntimeError, f"set-url origin {re.escape(remote.UPSTREAM)}`"):
            remote.origin(clone)
        # The positive control: a checkout's network origin is named in the fix, and URLs pass.
        git(bare, "config", "remote.origin.url", "https://example.com/fork/example-project.git")
        with self.assertRaisesRegex(RuntimeError, "set-url origin https://example.com/fork/example-project.git`"):
            remote.origin(clone)
        for url, sent in [(remote.UPSTREAM, remote.UPSTREAM),
                          ("git@github.com:vocaro/queuekeeper.git", remote.UPSTREAM),
                          ("ssh://git@github.com/vocaro/queuekeeper.git",
                           "ssh://git@github.com/vocaro/queuekeeper.git"),
                          ("worker:repositories/example-project.git", "worker:repositories/example-project.git")]:
            git(clone, "remote", "set-url", "origin", url)
            self.assertEqual(remote.origin(clone), sent)

    SHOW_ORIGIN = ("git", "config", "--get", "remote.origin.url")

    def policy_reader(self, folder):
        """A policy reader whose code is in folder, as a project that is its own policy's source has."""
        module = folder / ".build/policy.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text("def read(root, stream=None): return None\n")
        names = {}
        exec(compile(module.read_text(), str(module), "exec"), names)  # noqa: S102 - the source above
        return patch.object(plugins, "POLICY", [names["read"]])

    def test_a_project_s_origin_reaches_the_checkout_made_for_it(self):
        # vocaro/queuekeeper#677: the repository there had no origin, so a fetch of the project's own failed.
        for url, sent in [("https://example.com/me/example.git", "https://example.com/me/example.git"),
                          ("git@github.com:me/example.git", "https://github.com/me/example.git"),
                          # No secret in a URL leaves this Mac.
                          ("https://me:secret@example.com/me/example.git", "https://example.com/me/example.git")]:
            with self.subTest(url=url):
                git(self.project, "config", "remote.origin.url", url)
                with self.policy_reader(self.project):
                    status, output, error = self.qk("remote", "admit", "--", *self.SHOW_ORIGIN)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(output.strip().splitlines()[-1], sent)
                self.assertNotIn("secret", output + error)

    def test_a_project_with_a_path_for_an_origin_is_sent_without_one_and_that_is_said(self):
        git(self.project, "config", "remote.origin.url", "/Users/someone/Development/example")
        status, output, error = self.qk("remote", "admit", "--", "git", "remote")
        self.assertEqual((status, output.strip()), (0, ""), error)
        self.assertIn("the checkout on another Mac gets no origin", error)
        self.assertIn("qk admit --here", error)

    def test_a_policy_reader_that_would_fetch_from_no_origin_keeps_the_work_here(self):
        for url, why in [("/Users/someone/Development/example", "a path on this Mac"), (None, "has no origin")]:
            with self.subTest(url=url), self.policy_reader(self.project):
                if url: git(self.project, "config", "remote.origin.url", url)
                else: git(self.project, "config", "--unset", "remote.origin.url")
                with contextlib.chdir(self.project): status, _output, error = self.qk("admit", "--", "true")
                self.assertEqual(status, 0, error)
                self.assertIn("queuekeeper: the command runs on this Mac", error)
                self.assertIn(why, error)
                self.assertNotIn(remote.UPSTREAM, error)
                # Nothing was sent.
                self.assertFalse((self.home / remote.ROOT / "repositories").exists())

    def test_work_whose_folder_name_is_another_project_s_there_runs_here(self):
        git(self.project, "config", "remote.origin.url", "https://example.com/me/example.git")
        self.assertEqual(self.qk("remote", "admit", "--", "true")[0], 0)
        repository = self.home / remote.ROOT / "repositories/example.git"
        # Another project of that name: a history and an origin of its own.
        git(self.project, "checkout", "-q", "--orphan", "other")
        commit_all(self.project)
        git(self.project, "config", "remote.origin.url", "https://example.com/other/example.git")
        with contextlib.chdir(self.project): status, _output, error = self.qk("admit", "--", "true")
        self.assertEqual(status, 0, error)
        self.assertIn("queuekeeper: the command runs on this Mac", error)
        self.assertIn("fake did not take it:", error)
        self.assertIn("another project of the same folder name, whose origin is https://example.com/me/example.git", error)
        self.assertIn("qk admit --here", error)
        self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), "https://example.com/me/example.git")

    def test_a_toolkit_with_uncommitted_changes_goes_as_a_snapshot_and_counts_for_no_commit(self):
        # historical issue 104: the toolkit's working tree goes as the project's does, where it used to
        # be refused and the work kept on this Mac, which reads that same tree.
        head = git(self.toolkit, "rev-parse", "HEAD")
        settings = self.toolkit / "queuekeeper.json"
        settings.write_text(settings.read_text() + "\n")
        (self.toolkit / "untracked.txt").write_text("new\n")
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["commit"], receipt["snapshot"]), (self.commit, False))
        self.assertEqual((receipt["toolkitHead"], receipt["toolkitSnapshot"]), (head, True))
        self.assertEqual(git(self.toolkit, "rev-parse", f"{receipt['toolkit']}^"), head)
        self.assertIn(f"with the toolkit at {receipt['toolkit'][:12]}, a snapshot of its working tree on {head[:12]}",
                      error)
        # Another Mac ran the snapshot, untracked file included.
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), receipt["toolkit"])
        self.assertEqual((kit / "queuekeeper.json").read_text(), settings.read_text())
        self.assertTrue((kit / "untracked.txt").is_file())
        # The toolkit checkout's own HEAD, index and working tree are as they were.
        self.assertEqual(git(self.toolkit, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.toolkit, "status", "--porcelain"), "M queuekeeper.json\n?? untracked.txt")
        # A run on a toolkit no branch holds is no pass of the project's commit.
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        status, _output, error = self.qk("remote", "admit", "--", "true")
        self.assertEqual(status, 0, error)
        # The positive control: with the toolkit committed, the same commit's run is a pass.
        git(self.toolkit, "checkout", "--", "queuekeeper.json")
        (self.toolkit / "untracked.txt").unlink()
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["toolkit"], receipt["toolkitHead"], receipt["toolkitSnapshot"]), (head, head, False))
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def sent_toolkit(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), receipt["toolkit"])
        return receipt, error

    def test_a_clean_toolkit_checkout_on_main_only_behind_sends_origin_main(self):
        # historical issue 227: a dispatch sends origin/main's toolkit, and says so, rather than the HEAD of a
        # shared checkout left behind while a process ran from it.
        upstream, head = self.landed_ahead()
        receipt, error = self.sent_toolkit()
        self.assertEqual((receipt["toolkit"], receipt["toolkitHead"], receipt["toolkitCheckoutHead"],
                          receipt["toolkitSnapshot"]), (upstream, upstream, head, False))
        self.assertTrue((self.checkout(0).parent / "example-project/landed.txt").is_file())
        said = " ".join(error.split())
        self.assertIn(f"sending the toolkit at origin/main's {upstream[:12]}, not the shared checkout's HEAD "
                      f"{head[:12]}, which is clean, on main and 1 commit behind it", said)
        self.assertNotIn("behind its origin/main (last landed", said)
        # The checkout itself is untouched, and a landed toolkit counts for the project's commit.
        self.assertEqual((git(self.toolkit, "rev-parse", "HEAD"), git(self.toolkit, "status", "--porcelain")), (head, ""))
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def test_a_toolkit_checkout_dirty_on_another_branch_diverged_or_current_sends_its_own_tree(self):
        # The negative controls: each keeps #104's rule, and the first three still name the gap.
        def dirty():
            (self.toolkit / "untracked.txt").write_text("new\n")
            return False

        def other_branch():
            git(self.toolkit, "checkout", "-q", "-b", "other")
            return False

        def diverged():
            (self.toolkit / "own.txt").write_text("a commit of its own\n")
            commit_all(self.toolkit)
            return False

        def current():
            git(self.toolkit, "update-ref", "refs/remotes/origin/main", git(self.toolkit, "rev-parse", "HEAD"))
            return True

        start = git(self.toolkit, "rev-parse", "HEAD")
        # Diverged comes last: another Mac's policy refresh fetches main, which must never move back.
        for make in (dirty, other_branch, current, diverged):
            with self.subTest(make.__name__):
                git(self.toolkit, "checkout", "-q", "main")
                git(self.toolkit, "reset", "-q", "--hard", start)
                git(self.toolkit, "clean", "-q", "-fd")
                upstream, _ = self.landed_ahead()
                is_current = make()
                head = git(self.toolkit, "rev-parse", "HEAD")
                receipt, error = self.sent_toolkit()
                sent = git(self.toolkit, "rev-parse", f"{receipt['toolkit']}^") if make is dirty else receipt["toolkit"]
                self.assertEqual(sent, head)
                self.assertEqual((receipt["toolkitHead"], receipt["toolkitCheckoutHead"]), (head, head))
                self.assertEqual(receipt["toolkitSnapshot"], make is dirty)
                said = " ".join(error.split())
                self.assertNotIn("sending the toolkit at origin/main", said)
                if is_current: self.assertNotIn("behind its origin/main", said)
                else: self.assertIn(f"is 1 commit behind its origin/main", said)
        git(self.toolkit, "checkout", "-q", "main")

    def test_work_taken_here_after_origin_main_was_sent_runs_while_the_checkout_is_as_it_was(self):
        # A run here reads the checkout, so what it must still hold is the checkout's HEAD, not origin/main's tree.
        upstream, head = self.landed_ahead()
        kit = {"commit": upstream, "head": upstream, "checkoutHead": head, "behind": 1}
        offered = remote.Offer("check", "`qk run --here check`", lambda host, sent: 0)
        offered.sent = {"commit": self.commit, "kit": kit}
        with patch.object(remote, "TOOLKIT_ROOT", self.toolkit):
            self.assertIsNone(remote.changed_since(self.project, offered))
            (self.toolkit / "queuekeeper.json").write_text("{}\n")
            self.assertIn("toolkit's working tree changed after", remote.changed_since(self.project, offered))

    def test_a_dispatch_fast_forwards_the_farm_macs_own_toolkit_checkout_and_runs_whatever_became_of_it(self):
        base = Path(self.temp.name) / "kit-origin"
        where = f"fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT}"
        # None there: said, and the run goes on.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: left {where} as it is: there is no git checkout at ~/{offload_host.TOOLKIT_CHECKOUT}",
                      error)
        _origin, seed, checkout = toolkit_clone(base, self.home)
        start = git(checkout, "rev-parse", "HEAD")
        tip = land(seed)
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: updated {where} from {start[:12]} to {tip[:12]}, 1 commit of origin/main", error)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), tip)
        self.assertIn(f"check at {self.commit[:12]}", error)
        # The work ran from the dispatched toolkit checkout, never from this one.
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual(receipt["toolkit"], git(self.toolkit, "rev-parse", "HEAD"))
        # Current: nothing said.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("toolkit checkout", error)
        # Changes there: left as they are, said, and the run goes on.
        land(seed, "more.txt")
        (checkout / "README.md").write_text("the owner's edit\n")
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: left {where} at {tip[:12]} as it is: it has 1 changed or untracked path: README.md",
                      error)
        self.assertEqual((git(checkout, "rev-parse", "HEAD"), (checkout / "README.md").read_text()),
                         (tip, "the owner's edit\n"))
        self.assertIn(f"check at {self.commit[:12]}", error)

    def test_a_toolkit_update_that_breaks_stops_no_run(self):
        _origin, seed, checkout = toolkit_clone(Path(self.temp.name) / "kit-origin", self.home)
        land(seed)
        start = git(checkout, "rev-parse", "HEAD")
        # Its lock is a directory, which no open can take: the update fails, and says so.
        lock = self.home / remote.ROOT / offload_host.UPDATE_LOCK
        lock.mkdir(parents=True)
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"as it is: its lock in {self.home / remote.ROOT} could not be opened", error)
        self.assertIn(f"check at {self.commit[:12]}", error)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), start)

    def test_a_reap_before_a_dispatch_is_printed_and_its_problem_stops_no_run(self):
        item = {"name": "Example Duo 1", "udid": "U", "pid": 7, "reason": "it has run 3.0 h"}
        for report, said in [({"stopped": [item], "problem": None}, "remote: on fake, stopped Example Duo 1 (U), PID 7: it has run 3.0 h"),
                             ({"stopped": [], "problem": "the device record could not be read"},
                              "remote: on fake, stopped no further simulator: the device record could not be read")]:
            answer = shlex.quote(json.dumps({"leftovers": [], "reap": report}))
            with self.subTest(said), patch.object(remote, "census_command", return_value=f"echo {answer}") as census:
                status, output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 0, output + error)
            self.assertIn(said, error)
            self.assertEqual(census.call_args[0][1], {"pools": []})
            self.assertIn(f"check at {self.commit[:12]}", error)

    def test_the_farm_macs_credential_file_is_the_runs_only_git_credential_helper(self):
        log = self.project / ".build/queuekeeper/remote/helpers/run.log"
        self.assertEqual(self.qk("remote", "run", "helpers")[0], 0)
        self.assertNotIn("store", log.read_text())
        credentials = self.home / remote.ROOT / "git-credentials"
        credentials.write_text("https://someone:dummy-not-a-token@example.invalid\n")
        self.assertEqual(self.qk("remote", "run", "helpers")[0], 0)
        text = log.read_text()
        # An empty value resets the helpers that system and global configuration name.
        self.assertIn(f"'', 'store --file={credentials}']", text)
        self.assertIn("['username=someone']", text)

    def test_a_kept_keychain_password_that_cannot_unlock_the_login_keychain_refuses_the_run(self):
        # Without a kept password a run unlocks nothing, as before keep-unlocked.
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", "print('the work ran')")
        self.assertEqual(status, 0, output + error)
        self.assertIn("the work ran", output)
        # The run's keychain line says "unlocked PATH for this run's session"; the policy it prints speaks of
        # unlocked screens, so the check is for that line.
        self.assertNotIn("for this run's session", output + error)
        # A kept password for a login keychain this other Mac does not have: the run does not start. The desktop
        # plugin unlocks before the first lane there, the provision lane, whose output says why and how to fix it.
        kept = self.home / remote.ROOT / offload_host.KEYCHAIN_PASSWORD
        kept.write_text("not a real password\n")
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", "print('the work ran')")
        self.assertEqual(status, 2, output + error)
        login = self.home / offload_host.KEYCHAINS / offload_host.LOGIN_KEYCHAIN
        self.assertIn(f"{kept} holds the password of {login}, which is not there", output + error)
        # The project holds no copy of the launcher, so the fix names the installed qk (vocaro/queuekeeper#339).
        self.assertIn("run `qk keychain keep-unlocked --target ", output + error)
        self.assertNotIn("scripts/qk keychain", output + error)
        self.assertNotIn("the work ran", output)

    def racing_git(self):
        """Put a stand-in for git first on PATH. With FAKE_PUSH set, a push to a repository whose path holds
        FAKE_PUSH_ONLY (any, unset) fails as one that loses the race for the commit's ref to another session's
        push of the same commit does, after the winner's push lands the ref (race); after that and the winner's
        dispatch placing the commit, which deletes the ref, before it names the commit as a checkout's (placed),
        and once it has (cached); or with the ref naming another commit (other). With fail it lands nothing, and with full it
        fails as a full disk does. FAKE_PUSH_RACES (1) of the pushes do so; the later ones are git's own."""
        real = shutil.which("git")
        wrapper = self.tools / "git"
        wrapper.write_text(f"""#!/bin/sh
if [ "$3" = push ] && [ -n "$FAKE_PUSH" ]; then
    for word; do target=$refspec; refspec=$word; done
    case "$target" in *"${{FAKE_PUSH_ONLY:-}}"*) ;; *) exec {shlex.quote(real)} "$@" ;; esac
    bare="$FAKE_HOME/${{target#*:}}" commit="${{refspec%%:*}}" ref="${{refspec#*:}}"
    count="$bare.races"
    races=$(cat "$count" 2>/dev/null || echo 0)
    [ "$races" -lt "${{FAKE_PUSH_RACES:-1}}" ] || exec {shlex.quote(real)} "$@"
    echo $((races + 1)) > "$count"
    case "$FAKE_PUSH" in
    fail) ;;
    full) echo "error: unpack failed: unpack-objects abnormal exit: No space left on device" >&2; exit 1 ;;
    *) {shlex.quote(real)} "$@" || exit ;;
    esac
    case "$FAKE_PUSH" in
    placed|cached) {shlex.quote(real)} --git-dir "$bare" update-ref -d "$ref"
        {shlex.quote(real)} --git-dir "$bare" update-ref -d "refs/queuekeeper/checkouts/$commit" ;;
    other) {shlex.quote(real)} --git-dir "$bare" update-ref "$ref" "$commit^" ;;
    esac
    [ "$FAKE_PUSH" = cached ] && {shlex.quote(real)} --git-dir "$bare" update-ref "refs/queuekeeper/checkouts/$commit" "$commit"
    echo "error: cannot lock ref '$ref': reference already exists" >&2
    exit 1
fi
exec {shlex.quote(real)} "$@"
""")
        host_isolation.executable(wrapper)

    def raced(self, mode, *, races=1, only="", pushes=None):
        """qk run gate with racing_git's mode, from a new commit, so that each race starts afresh."""
        for count in (self.home / remote.ROOT / "repositories").glob("*.races"): count.unlink()
        (self.project / "README.md").write_text(f"{mode} {races} {only} {pushes}\n")
        commit = commit_all(self.project)
        variables = {"FAKE_PUSH": mode, "FAKE_PUSH_RACES": str(races), "FAKE_PUSH_ONLY": only}
        with patch.dict(os.environ, variables), patch.object(remote, "RACE_PAUSE", 0.01), \
                patch.object(remote, "RACE_PUSHES", pushes or remote.RACE_PUSHES):
            status, output, error = self.run_here("gate")
        return commit, status, output + error

    def test_a_push_that_loses_the_race_for_a_ref_the_farm_mac_holds_has_sent_the_commit(self):
        self.racing_git()
        self.qk("remote", "run", "gate")  # the repositories there, and a commit with a parent there
        ran = self.project / ".build/queuekeeper/remote/gate"
        for mode, only in [("race", ""), ("cached", ""), ("placed", ""), ("placed", "example-project.git")]:
            with self.subTest(mode=mode, only=only):
                commit, status, said = self.raced(mode, only=only)
                self.assertEqual(status, 0, said)
                self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)
                self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}", (ran / "run.log").read_text())
                sends = json.loads((ran / "source.json").read_text())["preparation"]["sends"]
                raced = [sent for sent in sends if only in sent["repository"]]
                # The ref gone with neither ref naming the commit, it is pushed again, and that push lands it.
                again = mode == "placed"
                self.assertEqual("pushing it again" in said, again, said)
                self.assertEqual("all the same: another session's push of the commit took its ref first" in said,
                                 not again, said)
                for sent in raced:
                    self.assertEqual(sent.get("attempts"), 2 if again else None, sent)
                    self.assertEqual("race" in sent, not again, sent)
                    if again:
                        self.assertEqual(sent["status"], 0)
                        self.assertTrue(any("reference already exists" in line for line in sent["raced"][0]), sent)
        # The regression, historical issue 152: with one push, as before, the toolkit's commit placed by the
        # winning dispatch stopped the lane with exit 78, advising a repair.
        commit, status, said = self.raced("placed", only="example-project.git", pushes=1)
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn("lost the race for the commit's ref", said)
        # Each push losing the race and landing nothing names the race, not a repair, and nothing runs.
        local = self.project / ".build/queuekeeper/gate"
        commit, status, said = self.raced("fail", races=remote.RACE_PUSHES)
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"fake did not receive {commit[:12]} into ~/", said)
        self.assertIn(f"each of its {remote.RACE_PUSHES} pushes lost the race for the commit's ref", said)
        self.assertIn("`git ls-remote` listed neither ref", said)
        self.assertIn("start dispatches of one commit a few seconds apart; nothing on fake needs repair", said)
        self.assertNotIn("free space", said)
        self.assertEqual(said.count("pushing it again"), remote.RACE_PUSHES - 1, said)
        self.assertFalse(local.exists())
        # A ref that names another commit is no race won, and a failure that is no race is not pushed again.
        commit, status, said = self.raced("other")
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"names {git(self.project, 'rev-parse', commit + '^')[:12]} instead", said)
        self.assertNotIn("pushing it again", said)
        commit, status, said = self.raced("full")
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"fake did not receive {commit[:12]}", said)
        self.assertIn("No space left on device", said)
        self.assertIn("or free space there, until the push succeeds", said)
        self.assertNotIn("pushing it again", said)
        self.assertNotIn("lost the race", said)
        self.assertFalse(local.exists())

    def index(self, checkout=None):
        return Path(git(checkout or self.project, "rev-parse", "--path-format=absolute", "--git-path", "index"))

    def test_uncommitted_work_runs_on_the_farm_mac_as_a_snapshot_and_leaves_the_session_as_it_was(self):
        base = self.work_in_progress()
        before = self.session()
        self.assertTrue(before["cached"] and before["diff"] and before["branch"], before)
        results = self.project / ".build/queuekeeper/remote/gate"
        for filtered in [[], ["--", "a"]]:
            with self.subTest(filtered):
                # Read after git status, which may refresh the index's file stats.
                index = self.index().read_bytes()
                status, output, error = self.run_here("gate", *filtered)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(self.index().read_bytes(), index)
                self.assertEqual(self.session(), before)
                receipt = json.loads((results / "source.json").read_text())
                snapshot = receipt["commit"]
                self.assertEqual((receipt["head"], receipt["snapshot"], receipt["arguments"]), (base, True, filtered[1:]))
                self.assertEqual(git(self.project, "rev-parse", f"{snapshot}^@"), base)
                self.assertEqual(receipt["result"]["receipt"]["project"]["revision"], snapshot)
                self.assertIn(f"remote: sending {snapshot[:12]}, a snapshot of the working tree on {base[:12]}, to fake",
                              error)
                self.assertIn(f"gate at {snapshot[:12]}, a snapshot of the working tree on {base[:12]}, on ", error)
                # Another Mac ran the working tree: the edit rather than what is staged, without the
                # deleted file, with the new one, and without the ignored input, which stays here.
                checkout = self.checkout(0)
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), snapshot)
                self.assertIn(f"Ran 2 tests in {checkout.resolve()}", (results / "run.log").read_text())
                self.assertEqual((checkout / "edited.txt").read_text(), "edited\n")
                self.assertFalse((checkout / "deleted.txt").exists())
                self.assertEqual((checkout / "new.txt").read_text(), "new\n")
                self.assertFalse((checkout / "ignored-input.txt").exists())
                self.assertNotIn("ignored-input.txt", git(self.project, "ls-tree", "-r", "--name-only", snapshot))
                self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        # No branch or other ref of the session's holds a snapshot.
        self.assertEqual(git(self.project, "for-each-ref", "--contains", snapshot), "")
        self.assertEqual(git(self.project, "stash", "list"), "")

    def test_a_snapshots_result_never_counts_as_a_pass_of_head_or_of_the_snapshot(self):
        base = self.work_in_progress()
        status, _output, error = self.run_here("gate")
        self.assertEqual(status, 0)
        # It says so as it sends the snapshot, naming what made one, and no ignored file
        # (historical issue 197).
        self.assertIn("remote: gate runs the working tree's uncommitted changes (deleted.txt, edited.txt, new.txt), "
                      "so its result is no commit's pass", error)
        receipt = self.project / ".build/queuekeeper/remote/gate/source.json"
        snapshot = json.loads(receipt.read_text())["commit"]
        self.assertEqual(json.loads(receipt.read_text())["result"]["exitStatus"], 0)
        for commit in [base, snapshot]:
            with self.subTest(commit):
                self.assertEqual(self.qk("remote", "passed", "gate", "--commit", commit)[0], 1)
                self.assertFalse((remote.store(self.project) / commit).exists())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 1)
        # Even a snapshot's receipt kept by commit counts for neither.
        for commit in [base, snapshot]:
            (remote.store(self.project) / commit).mkdir(parents=True)
            shutil.copyfile(receipt, remote.store(self.project) / commit / "gate.json")
            self.assertIsNone(remote.passed(self.project, "gate", commit))
        # The same work committed is a commit's run, and its pass counts.
        commit = commit_all(self.project)
        self.assertEqual(git(self.project, "rev-parse", f"{commit}^{{tree}}"),
                         git(self.project, "rev-parse", f"{snapshot}^{{tree}}"))
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("no commit's pass", error)
        self.assertEqual(json.loads(receipt.read_text())["snapshot"], False)
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)

    @without_toolkit
    def test_a_snapshot_holds_an_edit_that_kept_a_files_size_and_second_after_it_was_staged(self):
        # git trusts an entry's stats when the index is newer than the entry, in whole seconds, and
        # otherwise reads the file. Here the staging, the edit and the index all have one past second,
        # as a session's do when it stages a file and rewrites it at its size within a second, and the
        # snapshot comes later. ctime, which no test can set, is left out of git's comparison.
        git(self.project, "config", "core.trustctime", "false")
        edited = self.project / "edited.txt"
        edited.write_text("committed\n")
        base = commit_all(self.project)
        second = (int(time.time()) - 60) * 10**9
        edited.write_text("staged\n")
        os.utime(edited, ns=(second, second))
        git(self.project, "add", "edited.txt")
        edited.write_text("edited\n")
        for path in (edited, self.index()): os.utime(path, ns=(second, second))
        index = self.index().read_bytes()
        commit, head = remote.snapshot(self.project)
        self.assertEqual((git(self.project, "show", f"{commit}:edited.txt"), head), ("edited", base))
        self.assertEqual(self.index().read_bytes(), index)
        # The negative control: a copy of the index that is newer than its entries trusts the stats and
        # holds what was staged.
        copy = Path(self.temp.name) / "newer-index"
        shutil.copyfile(self.index(), copy)
        variables = {**remote.environment(), "GIT_INDEX_FILE": str(copy)}
        remote.git(self.project, "add", "-A", variables=variables)
        tree = remote.git(self.project, "write-tree", variables=variables)
        self.assertEqual(git(self.project, "show", f"{tree}:edited.txt"), "staged")
        # The session's own git, with its own index, reads the edit as the snapshot did.
        self.assertEqual(git(self.project, "diff", "--name-only"), "edited.txt")

    def test_offload_only_sends_uncommitted_work_as_a_snapshot(self):
        base = self.work_in_progress()
        status, output, error = self.run_here("--offload-only", "gate", "--", "a")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"], receipt["arguments"]), (base, True, ["a"]))
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), receipt["commit"])
        with self.busy_farm_mac():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake is busy: fake did not take it", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())

    def test_eng_remote_run_and_admit_send_uncommitted_work_as_a_snapshot(self):
        base = self.work_in_progress()
        before = self.session()
        status, output, error = self.qk("remote", "run", "check", "--", "a")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"]), (base, True))
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                         "print('new is', open('new.txt').read().strip())")
        self.assertEqual(status, 0, output + error)
        self.assertIn("new is new", output)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"]), (base, True))
        self.assertEqual(self.session(), before)

    @without_toolkit
    def test_a_tree_changed_only_in_ignored_files_runs_at_head_and_a_linked_worktree_keeps_its_own_index(self):
        (self.project / ".build").mkdir()
        (self.project / ".build/input").write_text("ignored\n")
        self.assertEqual(remote.snapshot(self.project), (self.commit, self.commit))
        # A session's linked worktree has an index of its own, which the snapshot copies.
        linked = Path(self.temp.name) / "linked"
        git(self.project, "worktree", "add", "-q", "-b", "session", str(linked))
        base = self.work_in_progress(linked)
        before, index = self.session(linked), self.index(linked).read_bytes()
        main = self.index().read_bytes()
        commit, head = remote.snapshot(linked)
        self.assertEqual(head, base)
        self.assertNotEqual(commit, base)
        self.assertEqual((self.index(linked).read_bytes(), self.index().read_bytes()), (index, main))
        self.assertEqual(self.session(linked), before)
        self.assertEqual(git(linked, "show", f"{commit}:edited.txt"), "edited")
        self.assertEqual(git(linked, "ls-tree", "-r", "--name-only", commit).split(),
                         [".gitignore", "edited.txt", "new.txt", "pkg/README.md", "queuekeeper.json"])

    def test_the_toolkit_runs_itself_without_a_second_checkout(self):
        settings = json.loads((self.toolkit / "queuekeeper.json").read_text())
        # Heavy, so another Mac's policy refresh fetches the toolkit's origin from its own checkout.
        settings["lanes"] = {"check": {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "minimumTests": 1,
                                       "resource": "heavy"}}
        (self.toolkit / "queuekeeper.json").write_text(json.dumps(settings))
        commit = commit_all(self.toolkit)
        with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(cli.main(["--project", str(self.toolkit), "remote", "run", "check"]), 0, error.getvalue())
        slot = self.home / remote.ROOT / "checkouts/example-project/0"
        self.assertEqual([path.name for path in slot.iterdir()], ["example-project"])
        self.assertEqual(git(slot / "example-project", "rev-parse", "HEAD"), commit)
        self.assertEqual([path.name for path in (self.home / remote.ROOT / "repositories").iterdir()],
                         ["example-project.git"])

    def relaying(self, **variables):
        """RELAYING_SSH in front of the stand-in ssh while the block runs, with these variables."""
        real, ssh = self.tools / "fake-ssh", self.tools / "ssh"
        if not real.exists():
            ssh.rename(real)
            ssh.write_text(RELAYING_SSH)
            host_isolation.executable(ssh)
            (self.tools / "relay.py").write_text(RELAY)
        return patch.dict(os.environ, {"FAKE_SSH_REAL": str(real), "FAKE_RELAY": str(self.tools / "relay.py"),
                                       "FAKE_PYTHON": sys.executable, "FAKE_PASSED": str(self.passed_file()),
                                       **variables})

    def passed_file(self):
        return Path(self.temp.name) / "passed"

    def passed(self):
        """The bytes that reached receive-pack in each push since the last call, as RELAY counted them."""
        counted = self.passed_file()
        found = [int(line) for line in counted.read_text().split()] if counted.exists() else []
        counted.unlink(missing_ok=True)
        return found

    def bare(self, name="example"):
        return self.home / remote.ROOT / f"repositories/{name}.git"

    def dispatched(self, lane="check"):
        """Run `qk remote run LANE`; return the bytes that reached the project's receive-pack and the
        receipt."""
        status, output, error = self.qk("remote", "run", lane)
        self.assertEqual(status, 0, output + error)
        passed = self.passed()
        # The project's push comes first, then the toolkit's.
        self.assertEqual(len(passed), 2, error)
        return passed[0], json.loads((self.project / f".build/queuekeeper/remote/{lane}/source.json").read_text()), error

    def test_a_push_sends_only_what_the_farm_macs_checkouts_lack(self):
        (self.project / "large.bin").write_bytes(os.urandom(LARGE))
        first = commit_all(self.project)
        kit = git(self.toolkit, "rev-parse", "HEAD")
        cached = lambda: git(self.bare(), "for-each-ref", "--format=%(refname)", offload_host.CACHE).split()
        with self.relaying():
            # Cold: another Mac holds nothing, so the whole history goes. Placing it deletes the ref that
            # carried it; its checkout holds it, detached. The same commit again: another Mac names what
            # its checkout holds, and nothing goes.
            cold, receipt, error = self.dispatched()
            self.assertEqual(git(self.bare(), "for-each-ref", remote.REF), "")
            passed, again, said = self.dispatched()
            self.assertGreaterEqual(cold, LARGE)
            self.assertLess(passed, 64 << 10)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["commit"], sent["status"], sent["transfer"], sent["advertised"]), (first, 0, "cold", 0))
            self.assertGreaterEqual(sent["bytes"], LARGE)
            self.assertEqual(list(sent["phases"]), ["connect", "pack", "transfer", "receiver"])
            self.assertEqual(sent["pushNegotiate"], None)
            self.assertIn(f"remote: sent {first[:12]} to ~/{remote.ROOT}/repositories/example.git in ", error)
            self.assertIn("cold: another Mac's checkouts hold no commit; it sent ", error)
            receipt, error = again, said
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["transfer"], sent["advertised"], sent["held"], sent["objects"]), ("warm", 1, 1, 0))
            self.assertIn("it sent nothing, the commit being there", error)
            self.assertEqual(receipt["preparation"]["sends"][1]["transfer"], "warm")
            self.assertEqual(cached(), [offload_host.CACHE + first])
            # A small change on it: only the new objects go.
            (self.project / "README.md").write_text("a small change\n")
            second = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertLess(passed, 64 << 10)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["commit"], sent["transfer"]), (second, "warm"))
            self.assertLessEqual(sent["objects"], 3)
            self.assertLess(sent["bytes"], 4 << 10)
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), second)
            self.assertEqual(git(self.checkout(0).parent / "example-project", "rev-parse", "HEAD"), kit)
            # A repository whose checkouts hold its commits only as detached worktrees, as one prepared before
            # historical issue 67 does. The negative control: pushed as queuekeeper pushed then, without the refs,
            # the next change takes its whole history along.
            for ref in cached(): git(self.bare(), "update-ref", "-d", ref)
            (self.project / "README.md").write_text("another change\n")
            third = commit_all(self.project)
            with contextlib.redirect_stderr(StringIO()):
                sent = remote.send(self.project, "fake", f"{remote.ROOT}/repositories/example.git", third)
            self.assertGreaterEqual(self.passed()[0], LARGE)
            self.assertEqual((sent["status"], sent["transfer"]), (0, "unknown"))
            git(self.bare(), "update-ref", "-d", f"{remote.REF}{third}")
            # Once the preparing connection names what the checkouts hold, the next change goes alone.
            (self.project / "README.md").write_text("a third change\n")
            fourth = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertLess(passed, 64 << 10)
            self.assertEqual(receipt["preparation"]["sends"][0]["transfer"], "warm")
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), fourth)
            # A missing cache: with the checkout gone, the refs go too, and the whole history again, although
            # its objects are still there.
            git(self.bare(), "worktree", "remove", "--force", str(self.checkout(0)))
            (self.project / "README.md").write_text("a fourth change\n")
            fifth = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertGreaterEqual(passed, LARGE)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["transfer"], sent["advertised"]), ("cold", 0))
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), fifth)
        # The preparation's other parts, another Mac's, and the queue's wait apart from them.
        seconds = receipt["preparation"]["seconds"]
        self.assertEqual(sorted(seconds), ["connection", "send", "staging"])
        self.assertEqual(sorted(receipt["result"]["phases"]), ["claim", "place", "provision", "work"])
        self.assertIsInstance(receipt["result"]["receipt"]["queueSeconds"], float)
        for side in ("here", "there"): self.assertTrue(receipt["preparation"]["git"][side].startswith("git version "))
        self.assertIn("remote: before the queue: here, staging ", error)
        self.assertIn("; then the queue's wait, ", error)
        # Each checkout's commit, and nothing else, is named: as many refs as checkouts at most.
        self.assertEqual(cached(), [offload_host.CACHE + fifth])

    def test_a_failed_push_negotiation_is_said_and_recorded_and_the_push_goes_on(self):
        negotiate = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "push.negotiate", "GIT_CONFIG_VALUE_0": "true"}
        failed = "warning: push negotiation failed; proceeding anyway with push"
        # Without protocol v2 at another Mac, Git says that negotiation failed, and pushes all the same.
        with self.relaying(FAKE_DROP_PROTOCOL="1", **negotiate):
            passed, receipt, error = self.dispatched()
        self.assertIn(f"remote: git push said: {failed}", error)
        for sent in receipt["preparation"]["sends"]:
            self.assertEqual((sent["status"], sent["pushNegotiate"], sent["negotiationFailed"]), (0, "true", True))
            self.assertIn(failed, sent["said"])
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), self.commit)
        # The positive control: with protocol v2 there, it negotiates, and a push says nothing beyond its progress.
        (self.project / "README.md").write_text("next\n")
        commit = commit_all(self.project)
        with self.relaying(**negotiate):
            passed, receipt, error = self.dispatched()
        self.assertNotIn("remote: git push said:", error)
        for sent in receipt["preparation"]["sends"]:
            self.assertEqual((sent["status"], sent["negotiationFailed"], sent["said"]), (0, False, []))
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)

    def throttled(self):
        """A commit with LARGE bytes that the relay takes about 26 s to pass, and the file that names the
        relay's PID and receive-pack's once it has started."""
        (self.project / "large.bin").write_bytes(os.urandom(LARGE))
        return commit_all(self.project), Path(self.temp.name) / "throttled"

    def ended(self, marker):
        """Wait, up to 30 s stretched by load, for the processes the throttled relay's marker names to end."""
        for pid in [int(word) for word in marker.read_text().split()]:
            deadline = time.monotonic() + stretched(30)
            while time.monotonic() < deadline:
                try: os.kill(pid, 0)
                except ProcessLookupError: break
                time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def nothing_received(self, commit):
        """Another Mac's repository holds nothing of a push that did not finish: not its commit, any object or
        its ref. receive-pack, which the closed connection ends with SIGPIPE, can leave its quarantine directory
        outside the repository's objects, which Git's prune removes."""
        self.assertNotEqual(subprocess.run(["git", "--git-dir", str(self.bare()), "cat-file", "-e", commit],
                                           capture_output=True).returncode, 0)
        counted = dict(line.split(": ") for line in git(self.bare(), "count-objects", "-v").splitlines())
        self.assertEqual((counted["count"], counted["in-pack"]), ("0", "0"))
        self.assertEqual([path.name for path in (self.bare() / "objects").iterdir() if path.name not in ("info", "pack")
                          and not path.name.startswith("tmp_objdir-incoming-")], [])
        self.assertEqual(git(self.bare(), "for-each-ref", remote.REF), "")
        self.assertFalse(self.checkout(0).exists())

    def failure_record(self, lane):
        records = list((self.project / ".build/queuekeeper/remote" / remote.DISPATCHES / lane).glob("*/source.json"))
        self.assertEqual(len(records), 1, records)
        record = json.loads(records[0].read_text())
        self.assertEqual((record["stage"], record["outcome"]), ("preparation", "failed-or-interrupted"))
        self.assertNotIn("result", record)
        return record

    # Fixed: the 2 s send bound is the behavior under test; its full-speed control below stretches it (#120).
    @patch.object(remote, "SEND_TIMEOUT", 2)
    def test_a_push_that_outlasts_its_bound_is_stopped_and_leaves_its_record_and_nothing_there(self):
        commit, marker = self.throttled()
        with self.relaying(FAKE_THROTTLE=str(32 << 10), FAKE_THROTTLED=str(marker)):
            started = time.monotonic()
            status, output, error = self.run_here("gate")
            # Stretched by load: at loads of 170 to 770 its stop took 46 to 155 s (#120). The stop itself is
            # proven below, by the timed-out send and nothing received.
            self.assertLess(time.monotonic() - started, stretched(20))
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn(f"queuekeeper: gate not run: the push of {commit[:12]} into ~/{remote.ROOT}/repositories/example.git on "
                      "fake did not finish in 2s and was stopped, so nothing ran there: ", error)
        self.ended(marker)
        self.nothing_received(commit)
        # Nothing ran here either, and the latest results hold no run of it.
        for place in (".build/queuekeeper/gate", ".build/queuekeeper/remote/gate"):
            self.assertFalse((self.project / place).exists())
        sent = self.failure_record("gate")["preparation"]["sends"][0]
        self.assertTrue(sent["timedOut"])
        self.assertNotEqual(sent["status"], 0)
        self.assertGreaterEqual(sent["seconds"], 2)
        self.assertIn("nothing ran on fake; the record of what was sent is ", error)
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 1)
        # The positive control: at full speed the same commit goes, cold, and runs, within a bound stretched by
        # load: at a load of 280 on 18 cores this push outlasted 2 s twice (#120).
        with self.relaying(), patch.object(remote, "SEND_TIMEOUT", stretched(2)):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertGreaterEqual(self.passed()[0], LARGE)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["preparation"]["sends"][0]["transfer"], "cold")
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)

    def test_a_stop_during_a_push_ends_it_at_once_and_runs_nothing(self):
        commit, marker = self.throttled()
        with self.relaying(FAKE_THROTTLE=str(32 << 10), FAKE_THROTTLED=str(marker)):
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "run", "check"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          preexec_fn=host_isolation.default_signals)
            try:
                deadline = time.monotonic() + stretched(60)
                while not marker.exists() and dispatcher.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
                time.sleep(0.5)
                stopped = time.monotonic()
                dispatcher.send_signal(signal.SIGTERM)
                output = dispatcher.communicate(timeout=stretched(60))[0].decode()
            finally:
                if dispatcher.poll() is None:
                    dispatcher.kill()
                    dispatcher.communicate()
        # The push alone would take about 26 s more. Stretched by load, as #120's ceiling is: the stop itself is
        # proven below, by the SIGTERM status, nothing received and the record of the stopped send.
        self.assertLess(time.monotonic() - stopped, stretched(10), output)
        self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
        self.ended(marker)
        self.nothing_received(commit)
        record = self.failure_record("check")
        self.assertIn(f"Stopped by SIGTERM while sending {commit[:12]} to fake", record["error"])
        self.assertTrue(record["preparation"]["sends"][0]["stopped"])
        self.assertFalse((self.project / ".build/queuekeeper/remote/check").exists())

    def test_concurrent_dispatches_of_one_commit_each_keep_their_own_results(self):
        # Two `qk remote admit` dispatches at once send one commit and file their results under one name,
        # the second held as the code before historical issue 67 could be (BARRIER_DRIVER): first to another
        # Mac that has no repository yet, then with a new commit to one that has. Their work there runs side by
        # side (TOGETHER), each in a checkout of its own.
        base, barrier = self.project / ".build/queuekeeper/remote", Path(self.temp.name) / "barrier"
        running = Path(self.temp.name) / "running"
        commit, filed = self.commit, set()
        for state in ("fresh", "warm"):
            with self.subTest(state):
                if state == "warm":
                    (self.project / "README.md").write_text("next\n")
                    commit = commit_all(self.project)
                for directory in (barrier, running):
                    shutil.rmtree(directory, ignore_errors=True)
                    directory.mkdir()
                dispatchers = {}
                # The two dispatches wait for each other at the barrier this long, stretched by load, and the
                # other Mac has a slot for each.
                with patch.dict(os.environ, {"FAKE_BARRIER": str(barrier), "FAKE_BARRIER_LIMIT": str(stretched(10)),
                                             "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "2"}):
                    for label in ("first", "second"):
                        dispatchers[label] = subprocess.Popen(
                            [sys.executable, "-c", BARRIER_DRIVER, str(self.toolkit / "src/python"), "--project",
                             str(self.project), "remote", "admit", "--", sys.executable, "-c", TOGETHER, str(running),
                             str(stretched(120)), f"print('ran {label}')"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    outputs = {label: dispatcher.communicate(timeout=stretched(300))[0].decode()
                               for label, dispatcher in dispatchers.items()}
                for label, dispatcher in dispatchers.items():
                    self.assertEqual(dispatcher.returncode, 0, outputs[label])
                # Each filed its own directory and named it. Both passed, so the one filed first goes when the
                # other files, unless its process still runs then, and the other names it as removed (superseded).
                own = {label: Path(re.search(r"this dispatch's alone in (\S+)", outputs[label])[1]).resolve()
                       for label in dispatchers}
                self.assertNotEqual(own["first"], own["second"])
                receipts = {}
                for label, directory in own.items():
                    if not directory.exists():
                        other = outputs["second" if label == "first" else "first"]
                        self.assertRegex(other, rf"remote: removed \S*{re.escape(directory.name)}: it passed")
                        continue
                    receipt = json.loads((directory / "source.json").read_text())
                    self.assertEqual(receipt["work"][-1], f"print('ran {label}')")
                    receipts[label] = receipt
                    self.assertEqual((directory / "output.log").read_text().splitlines()[-1], f"ran {label}")
                    self.assertEqual((receipt["commit"], receipt["result"]["exitStatus"]), (commit, 0))
                    # Each push succeeded, or lost the race for the commit's ref to the other's.
                    for sent in receipt["preparation"]["sends"]:
                        self.assertTrue(sent["status"] == 0 or "race" in sent, sent)
                self.assertTrue(receipts)
                # Each took a checkout of its own, the two warm ones once there are any, as each said of its claim.
                claims = [line for output in outputs.values() for line in output.splitlines()
                          if re.search(r": slot \d+: |checkout", line)]
                self.assertEqual(sorted(re.findall(r": slot (\d+): ", "\n".join(claims))), ["0", "1"], claims)
                # The fresh round's passes went once the warm round filed, their processes ended.
                self.assertFalse(any(path.exists() for path in filed))
                filed |= set(own.values())
                # The latest is one of them, whole, and nothing staged is left.
                self.assertIn(json.loads((base / "admit/source.json").read_text()), list(receipts.values()))
                self.assertEqual(sorted(path.name for path in base.iterdir()),
                                 sorted([remote.DISPATCHES, ".admit.lock", "admit"]))
                self.assertEqual({git(self.checkout(slot), "rev-parse", "HEAD") for slot in (0, 1)}, {commit}, claims)


if __name__ == "__main__":
    unittest.main()
