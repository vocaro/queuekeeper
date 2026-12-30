"""A scratch home for the tests of `qk disk`, with a project folder that is a Git repository only where a test makes it
one: most of the rules never ask Git anything, and a repository takes several processes (vocaro/queuekeeper#588)."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import host_isolation  # noqa: F401 -- protect host services before the imports below
from queuekeeper import disk
from test_support import native_git

USES = ()

LATER = time.time() + 10 * 86400  # every fixture looks idle from here


def git(cwd, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=str(native_git.CONFIG), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                       GIT_AUTHOR_EMAIL="test@example.com", GIT_COMMITTER_NAME="Test",
                       GIT_COMMITTER_EMAIL="test@example.com")
    return subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True,
                          env=environment).stdout.strip()


def commit(cwd, name, text):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


class Fixture(unittest.TestCase):
    """A fresh home for each test, whose Development/Project is a plain folder until the test calls repository(). A test
    of anything that lists the main checkouts, or reads a project's Git state, needs that call: without a repository
    the rules pass the project over, and a test that expects no item would pass without testing anything."""
    HOST = disk.Host

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.home = self.root / "home"
        self.development = self.home / "Development"
        self.main = self.development / "Project"
        self.main.mkdir(parents=True)

    def repository(self):
        """Make the project a repository with one commit, which origin/main has too."""
        git(self.main, "init", "-q", "-b", "main")
        (self.main / "README").write_text("first\n")
        git(self.main, "add", "README")
        git(self.main, "commit", "-q", "-m", "README")
        self.publish()

    def publish(self):
        """Point origin/main at the main checkout's HEAD, as a fetch would."""
        git(self.main, "update-ref", "refs/remotes/origin/main", "HEAD")

    def worktree(self, name, parent=None, branch=None):
        path = (parent or self.main / ".claude/worktrees") / name
        git(self.main, "worktree", "add", "-q", *(["-b", branch] if branch else ["--detach"]), str(path), "origin/main")
        return path

    def host(self, processes=(), now=LATER, **values):
        return self.HOST(home=self.home, development=self.development, now=now, min_idle=86400,
                         processes=list(processes), **values)

    def items(self, host, categories=None):
        return {item.path: item for item in disk.inventory(host, disk.Sizes(measure=False), categories)}
