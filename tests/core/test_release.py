"""The release script (tools/release.py, vocaro/queuekeeper#348): every version reference agrees, and a release is
bumped and published in two steps that refuse what they should, run against a temporary repository with a stand-in gh.
Also the core's one version source, `queuekeeper.__version__` (vocaro/queuekeeper#350)."""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from test_support import boundaries

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/release.py"


def loaded():
    spec = importlib.util.spec_from_file_location("release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = loaded()

NOTES = """Queuekeeper is a merge queue.

## Install

```sh
brew install vocaro/tap/queuekeeper
```

Follow the [guide](https://github.com/vocaro/queuekeeper/blob/v3.0.0/README.md#getting-started).

## Thanks

To everyone.
"""


SUMMARY = "### Added\n\n- A lane now estimates its wait."
CHANGELOG = f"# Changelog\n\n## Unreleased\n\n{SUMMARY}\n\n## 1.0.0 - 2026-11-22\n\n- First release.\n"


def write(root, path, text):
    file = Path(root) / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def pyproject(name, version, *pins, optional=(), build=()):
    def listed(entries):
        return ", ".join(f'"{entry}"' for entry in entries)
    return (f'[build-system]\nrequires = [{listed(["setuptools>=68", *build])}]\nbuild-backend = "setuptools.build_meta"\n\n'
            f'[project]\nname = "{name}"\nversion = "{version}"\nrequires-python = ">=3.14"\ndependencies = [{listed(pins)}]\n'
            + (f'\n[project.optional-dependencies]\nextra = [{listed(optional)}]\n' if optional else ""))


NAMES = "tests/architecture/module_names.json"


def names(*modules):
    return json.dumps({"modules": sorted(modules)}, indent=2) + "\n"


def tree(root, version="1.0.0"):
    """A checkout with each kind of reference a release rewrites, all reading version: the version fields, and the
    exact pins between its packages among dependencies, optional dependencies and build requirements."""
    write(root, "pyproject.toml", pyproject("queuekeeper", version))
    write(root, "src/python/queuekeeper/__init__.py", '"""Queuekeeper."""\n\n__version__ = _version()\n')
    write(root, "plugins/mcp/src/queuekeeper_mcp/server.py",
          'NAME = "queuekeeper"\nVERSION = core_version()\nPROTOCOL_VERSIONS = ("2025-06-18",)\n')
    write(root, "plugins/mcp/pyproject.toml", pyproject("queuekeeper-mcp", version, f"queuekeeper=={version}",
                                                        optional=[f"queuekeeper-apple=={version}"]))
    write(root, "plugins/mobile/pyproject.toml", pyproject("queuekeeper-mobile", version, f"queuekeeper == {version}"))
    write(root, "plugins/apple/pyproject.toml", pyproject("queuekeeper-apple", version, f"queuekeeper=={version}",
                                                          f"queuekeeper-mobile=={version}",
                                                          build=[f"queuekeeper=={version}"]))
    write(root, "plugins/apple/src/queuekeeper_apple/shards.py", 'EVENT_STREAM_VERSION = "0"\n')
    write(root, "queuekeeper-workspace.json", json.dumps({"queuekeeper_apple": {"source": "plugins/apple/src"},
                                                          "queuekeeper_mcp": {"source": "plugins/mcp/src"}}))
    write(root, NAMES, names("queuekeeper", "queuekeeper_apple.shards", "queuekeeper_mcp.server"))


class VersionsAgree(unittest.TestCase):
    def test_every_version_reference_in_this_checkout_agrees(self):
        found, problems = release.survey(release.WorkingTree(ROOT))
        self.assertEqual(problems, [])
        components = json.loads((ROOT / "queuekeeper-workspace.json").read_text())
        self.assertCountEqual([r.path for r in found if r.label == "version"], boundaries.pyprojects(components))
        # Each plugin pins the core and every plugin its component requires, so a release rewrites those too.
        pinned = [(f"{PurePosixPath(item['source']).parent}/pyproject.toml", f"pin {name.replace('_', '-')}")
                  for item in components.values() for name in ["queuekeeper", *item["requires"]]]
        self.assertCountEqual([(r.path, r.label) for r in found if r.label != "version"], pinned)
        # The core's version is what its pyproject.toml says, read without package metadata.
        import queuekeeper
        self.assertEqual({r.value for r in found}, {queuekeeper.__version__})
        with open(ROOT / "pyproject.toml", "rb") as file:
            self.assertEqual(tomllib.load(file)["project"]["version"], queuekeeper.__version__)

    def test_each_disagreement_and_each_uncovered_plugin_or_constant_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree(root)
            self.assertEqual(release.survey(release.WorkingTree(root))[1], [])
            write(root, "plugins/mobile/pyproject.toml",
                  pyproject("queuekeeper-mobile", "1.0.1", "queuekeeper==1.0.0"))
            write(root, "plugins/apple/pyproject.toml",
                  pyproject("queuekeeper-apple", "1.0.0", "queuekeeper>=1.0,<2", "queuekeeper-mobile==0.9.0"))
            write(root, "plugins/mcp/src/queuekeeper_mcp/server.py", 'VERSION = "1.0.0"\n')
            write(root, "plugins/stray/README.md", "No pyproject.\n")
            # A plugin added later is held to the same, whatever the list and however the name is written.
            write(root, "plugins/loose/pyproject.toml",
                  pyproject("queuekeeper-loose", "1.0.0", "queuekeeper-gone==1.0.0", "Queuekeeper_Mobile~=1.0",
                            optional=["queuekeeper-mcp>=1.0"], build=["queuekeeper"]))
            write(root, "plugins/loose/src/queuekeeper_loose/__init__.py", '__version__ = "1.0.0"\n')
            found, problems = release.survey(release.WorkingTree(root))
            exact = "is not an exact pin; write it as {}==1.0.0, which a release rewrites"
            self.assertEqual(problems, [
                "plugins/apple/pyproject.toml:9: 'queuekeeper>=1.0,<2' " + exact.format("queuekeeper"),
                "plugins/loose/pyproject.toml:9: 'Queuekeeper_Mobile~=1.0' " + exact.format("queuekeeper-mobile"),
                "plugins/loose/pyproject.toml:12: 'queuekeeper-mcp>=1.0' " + exact.format("queuekeeper-mcp"),
                "plugins/loose/pyproject.toml:2: 'queuekeeper' " + exact.format("queuekeeper"),
                "plugins/loose/pyproject.toml does not depend on the core (queuekeeper)",
                "plugins/stray has no pyproject.toml, so its version is not covered",
                "plugins/loose/pyproject.toml:9: depends on queuekeeper-gone, which is no package here",
                "plugins/loose/src/queuekeeper_loose/__init__.py:1: __version__ stores a version that a release would "
                "have to rewrite; read queuekeeper.__version__, which the core's pyproject.toml gives",
                "plugins/mcp/src/queuekeeper_mcp/server.py:1: VERSION stores a version that a release would have to "
                "rewrite; read queuekeeper.__version__, which the core's pyproject.toml gives",
                "plugins/apple/pyproject.toml:9: pin queuekeeper-mobile reads 0.9.0, not 1.0.0",
                "plugins/mobile/pyproject.toml:7: version reads 1.0.1, not 1.0.0"])

    def test_dependencies_a_release_could_not_read_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree(root)
            text = pyproject("queuekeeper-mobile", "1.0.0", "queuekeeper==1.0.0")
            write(root, "plugins/mobile/pyproject.toml",
                  text.replace('requires-python', 'dynamic = ["optional-dependencies"]\nrequires-python'))
            self.assertEqual(release.survey(release.WorkingTree(root))[1], [
                "plugins/mobile/pyproject.toml: optional-dependencies is dynamic, so a release cannot rewrite the pins "
                "in it"])
            # A pin written so that its text cannot be found is not silently left behind.
            write(root, "plugins/mobile/pyproject.toml", text.replace('"queuekeeper==', '"queue\\u006beeper=='))
            self.assertEqual(release.survey(release.WorkingTree(root))[1], [
                "plugins/mobile/pyproject.toml: cannot locate 'queuekeeper==1.0.0' to rewrite; write it once, as a "
                "plain quoted string, for each list that holds it"])

    def test_the_core_stores_no_version_of_its_own(self):
        with tempfile.TemporaryDirectory() as directory:
            tree(directory)
            write(directory, "src/python/queuekeeper/__init__.py", "__version__ = '1.0.0'\n")
            self.assertEqual(release.survey(release.WorkingTree(Path(directory)))[1], [
                "src/python/queuekeeper/__init__.py:1: __version__ stores a version that a release would have to "
                "rewrite; read queuekeeper.__version__, which the core's pyproject.toml gives"])

    def test_the_check_step_exits_1_on_a_disagreement(self):
        with tempfile.TemporaryDirectory() as directory:
            tree(directory)
            out = io.StringIO()
            self.assertEqual(release.main(["check"], root=Path(directory), out=out), 0)
            self.assertIn("plugins/apple/pyproject.toml:7: version = 1.0.0", out.getvalue())
            write(directory, "pyproject.toml", pyproject("queuekeeper", "2.0.0"))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(release.main(["check"], root=Path(directory), out=io.StringIO()), 1)


class CoreVersion(unittest.TestCase):
    """queuekeeper.__version__, loaded from a copy of the core's __init__.py laid out as each install has it."""

    def version(self, pyproject_text=None, metadata="2.4.6"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init = root / "src/python/queuekeeper/__init__.py"
            init.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "src/python/queuekeeper/__init__.py", init)
            if pyproject_text is not None: (root / "pyproject.toml").write_text(pyproject_text)
            spec = importlib.util.spec_from_file_location(f"queuekeeper_copy_{uuid.uuid4().hex}", init)
            module = importlib.util.module_from_spec(spec)
            from importlib.metadata import PackageNotFoundError
            found = (dict(return_value=metadata) if metadata else
                     dict(side_effect=PackageNotFoundError("queuekeeper")))
            with patch("importlib.metadata.version", **found):
                spec.loader.exec_module(module)
            return module.__version__

    def test_a_checkout_reads_its_pyproject_before_any_metadata(self):
        self.assertEqual(self.version(pyproject("queuekeeper", "9.8.7")), "9.8.7")
        self.assertEqual(self.version(pyproject("queuekeeper", "9.8.7"), metadata=None), "9.8.7")

    def test_without_the_cores_pyproject_it_is_the_installed_distributions(self):
        self.assertEqual(self.version(), "2.4.6")
        self.assertEqual(self.version(pyproject("something-else", "3.0.0")), "2.4.6")
        self.assertEqual(self.version("not = [toml"), "2.4.6")

    def test_with_neither_it_is_unknown_and_importing_does_not_raise(self):
        self.assertEqual(self.version(metadata=None), "unknown")
        self.assertEqual(self.version('[project]\nname = "queuekeeper"\n', metadata=None), "unknown")


class Repository(unittest.TestCase):
    """A clone of a bare origin whose main holds tree() at 1.0.0, tagged v1.0.0, and two commits after the tag."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        stubs = self.base / "bin"
        stubs.mkdir()
        self.calls = self.base / "gh-calls.jsonl"
        host_isolation.executable(stubs / "gh", f"""#!{sys.executable}
import json, sys
with open({str(self.calls)!r}, "a") as log: log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]: print({NOTES!r})
""")
        self.enterContext(patch.dict(os.environ, {
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}))
        self.origin, self.repo = self.base / "origin.git", self.base / "repo"
        self.git(self.base, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.base, "clone", "-q", str(self.origin), str(self.repo))
        tree(self.repo)
        write(self.repo, "CHANGELOG.md", CHANGELOG)
        write(self.repo, release.FORMULA, (ROOT / release.FORMULA).read_text())
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "Start")
        self.git(self.repo, "tag", "-a", "v1.0.0", "-m", "Queuekeeper 1.0.0")
        for subject in ("Add a lane", "Fix a wait"):
            write(self.repo, "notes.txt", subject)
            self.git(self.repo, "add", ".")
            self.git(self.repo, "commit", "-qm", subject)
        self.git(self.repo, "push", "-q", "origin", "HEAD:main", "v1.0.0")
        self.git(self.repo, "fetch", "-q", "origin")

    def git(self, cwd, *words):
        return subprocess.run(["git", *words], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    def step(self, *argv):
        """Run a step; its exit status, standard output and standard error."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            status = release.main(list(argv), root=self.repo, out=out)
        return status, out.getvalue(), err.getvalue()

    def refused(self, reason, *argv):
        head = self.git(self.repo, "rev-parse", "HEAD")
        status, _, err = self.step(*argv)
        self.assertEqual(status, 1, err)
        self.assertIn(reason, err)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)
        return err

    def gh(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def land(self):
        """Bump to 1.1.0 and push the bump to origin's main, as the queue would."""
        self.assertEqual(self.step("bump", "1.1.0")[0], 0)
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")

    def archive(self, version, *without):
        """A release's source archive as GitHub makes it, less the files named. Its bytes are the same each
        time, so gzip records no time."""
        path = self.base / f"queuekeeper-{version}.tar.gz"
        with gzip.GzipFile(path, "wb", mtime=0) as packed, tarfile.open(fileobj=packed, mode="w") as archive:
            for name, text in {release.CORE: pyproject("queuekeeper", version), release.PACKAGED: ""}.items():
                if name in without: continue
                entry = tarfile.TarInfo(f"queuekeeper-{version}/{name}")
                entry.size = len(text)
                archive.addfile(entry, io.BytesIO(text.encode()))
        return path

    def land_changelog(self, contents):
        """Move origin/main to the given changelog, leaving the local checkout at that same commit."""
        write(self.repo, "CHANGELOG.md", contents)
        self.git(self.repo, "commit", "-qam", "Edit changelog")
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")


class Inventory(Repository):
    """The release step that lists the modules added since the last one (vocaro/queuekeeper#606)."""

    def land_modules(self, added=(), removed=()):
        for path in added: write(self.repo, path, '"""A module."""\n')
        for path in removed: (self.repo / path).unlink()
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "Change modules")
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")

    def listed(self):
        return json.loads((self.repo / NAMES).read_text())["modules"]

    def test_modules_added_apart_need_no_inventory_edit_and_bump_lists_them(self):
        self.land_modules(added=["src/python/queuekeeper/first.py"])
        self.land_modules(added=["plugins/apple/src/queuekeeper_apple/second.py"])
        before = self.listed()
        status, out, err = self.step("check")
        self.assertEqual(status, 0, err)
        self.assertIn(f"not yet in {NAMES}: queuekeeper.first (bump lists it)", out)
        self.assertIn(f"not yet in {NAMES}: queuekeeper_apple.second (bump lists it)", out)
        status, out, err = self.step("bump", "1.1.0")
        self.assertEqual(status, 0, err)
        self.assertIn("Listed 2 new module names", out)
        self.assertEqual(self.listed(), sorted([*before, "queuekeeper.first", "queuekeeper_apple.second"]))
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_bump_refuses_to_drop_a_listed_name(self):
        self.land_modules(removed=["plugins/apple/src/queuekeeper_apple/shards.py"])
        self.refused("queuekeeper_apple.shards is gone", "bump", "1.1.0")
        self.assertIn("queuekeeper_apple.shards", self.listed())
        status, out, err = self.step("check")
        self.assertEqual(status, 1, err)
        self.assertIn("problem: queuekeeper_apple.shards is gone", out)

    def test_bump_names_a_released_module_dropped_from_the_tree_and_the_inventory(self):
        write(self.repo, NAMES, names("queuekeeper", "queuekeeper_mcp.server"))
        self.land_modules(removed=["plugins/apple/src/queuekeeper_apple/shards.py"])
        status, out, err = self.step("bump", "1.1.0")
        self.assertEqual(status, 0, err)
        self.assertIn("Released in v1.0.0, and now gone", out)
        self.assertIn("\n  queuekeeper_apple.shards\n", out)


class Bump(Repository):
    def test_it_rewrites_the_version_fields_and_cuts_the_changelog_on_a_release_branch(self):
        status, out, err = self.step("bump", "1.1.0")
        self.assertEqual(status, 0, err)
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), "release-1.1.0")
        self.assertEqual(self.git(self.repo, "log", "-1", "--format=%B"), "Release Queuekeeper 1.1.0\n\nRefs #348")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        found, problems = release.survey(release.WorkingTree(self.repo))
        self.assertEqual(problems, [])
        self.assertEqual({r.value for r in found}, {"1.1.0"})
        self.assertEqual(len(found), 10)
        changelog = (self.repo / "CHANGELOG.md").read_text()
        self.assertRegex(changelog, r"## Unreleased\n\n## 1\.1\.0 - \d{4}-\d{2}-\d{2}\n")
        self.assertEqual(changelog.split("\n", 5)[5], CHANGELOG.split("\n", 3)[3])
        self.assertEqual(self.git(self.repo, "diff", "--stat", "HEAD~1", "HEAD", "--", "src", "plugins/mcp/src"), "")
        # The pins between the packages move with the version, wherever they are, and nothing else does.
        apple = (self.repo / "plugins/apple/pyproject.toml").read_text()
        self.assertEqual(apple, pyproject("queuekeeper-apple", "1.1.0", "queuekeeper==1.1.0", "queuekeeper-mobile==1.1.0",
                                          build=["queuekeeper==1.1.0"]))
        self.assertIn('extra = ["queuekeeper-apple==1.1.0"]', (self.repo / "plugins/mcp/pyproject.toml").read_text())
        self.assertIn('"queuekeeper == 1.1.0"', (self.repo / "plugins/mobile/pyproject.toml").read_text())
        self.assertIn('EVENT_STREAM_VERSION = "0"', (self.repo / "plugins/apple/src/queuekeeper_apple/shards.py").read_text())
        self.assertIn("python3 scripts/qk land --wait --json", out)
        # It lands nothing by itself.
        self.assertEqual(self.git(self.repo, "rev-parse", "origin/main"), self.git(self.repo, "rev-parse", "main"))
        self.assertEqual(self.gh(), [])

    def test_it_refuses_an_empty_unreleased_section_before_switching_branches(self):
        self.land_changelog(CHANGELOG.replace(SUMMARY, "### Added\n\n<!-- Write an entry here. -->"))
        self.refused("the Unreleased section of CHANGELOG.md is empty", "bump", "1.1.0")
        self.assertEqual(self.git(self.repo, "branch", "--list", "release-*"), "")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_it_refuses_a_tree_with_a_change_or_an_untracked_file(self):
        write(self.repo, "notes.txt", "edited")
        self.refused("the tree has changes", "bump", "1.1.0")
        self.git(self.repo, "checkout", "notes.txt")
        write(self.repo, "new.txt", "untracked")
        self.refused("the tree has changes", "bump", "1.1.0")

    def test_it_refuses_a_head_other_than_current_origin_main(self):
        write(self.repo, "notes.txt", "local")
        self.git(self.repo, "commit", "-qam", "Local")
        self.refused("is not origin/main", "bump", "1.1.0")
        # Behind: another clone moved origin's main, which the bump fetches.
        self.git(self.repo, "reset", "-q", "--hard", "origin/main")
        other = self.base / "other"
        self.git(self.base, "clone", "-q", str(self.origin), str(other))
        write(other, "notes.txt", "elsewhere")
        self.git(other, "commit", "-qam", "Elsewhere")
        self.git(other, "push", "-q", "origin", "HEAD:main")
        self.refused("is not origin/main", "bump", "1.1.0")

    def test_it_refuses_a_version_that_is_not_greater_or_not_x_y_z(self):
        self.refused("1.0.0 is not greater than the current version 1.0.0", "bump", "1.0.0")
        self.refused("0.9.9 is not greater", "bump", "0.9.9")
        self.refused("is not a version of the form X.Y.Z", "bump", "1.1")
        self.refused("is not a version of the form X.Y.Z", "bump", "v1.1.0")
        self.assertEqual(self.git(self.repo, "branch", "--list", "release-*"), "")

    def test_it_refuses_references_that_already_disagree(self):
        write(self.repo, "plugins/mobile/pyproject.toml", pyproject("queuekeeper-mobile", "1.0.0", "queuekeeper>=1.0,<2"))
        self.git(self.repo, "commit", "-qam", "Stray range")
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")
        err = self.refused("the version references disagree", "bump", "1.1.0")
        self.assertIn("plugins/mobile/pyproject.toml:9: 'queuekeeper>=1.0,<2' is not an exact pin", err)

    def test_a_new_major_version_needs_no_change_first(self):
        status, _, err = self.step("bump", "2.0.0")
        self.assertEqual(status, 0, err)
        self.assertEqual({r.value for r in release.survey(release.WorkingTree(self.repo))[0]}, {"2.0.0"})

    def test_it_refuses_a_release_branch_that_exists(self):
        self.git(self.repo, "branch", "release-1.1.0")
        self.refused("branch release-1.1.0 already exists", "bump", "1.1.0")


class Publish(Repository):
    """Publishing, with an empty Homebrew tap beside origin and an archive made here in place of GitHub's."""

    def setUp(self):
        super().setUp()
        self.notes = self.base / "notes.md"
        self.tap = self.base / "homebrew-tap.git"
        self.git(self.base, "init", "-q", "--bare", "-b", "main", str(self.tap))
        def download(url): return self.archive(url.rpartition("/v")[2].removesuffix(".tar.gz")).read_bytes()
        self.enterContext(patch.object(release, "download", download))
        # A try installs the landed commit itself, and this tree has no module that runs a packaged release.
        self.enterContext(patch.object(release, "PACKAGED", "src/python/queuekeeper/__init__.py"))
        self.brewed = self.base / "homebrew"
        self.brewed.mkdir()
        host_isolation.executable(self.base / "bin/brew", f"""#!{sys.executable}
import json, os, shutil, sys
from pathlib import Path
base, words = Path({str(self.brewed)!r}), sys.argv[1:]
kept = {{"list": base / "installed", "tap": base / "tap", "developer": base / "developer"}}
with open(base / "calls.jsonl", "a") as log: log.write(json.dumps([words, os.environ["XDG_CONFIG_HOME"]]) + "\\n")
fails = base / "fails"
if fails.exists() and words[0] == fails.read_text(): sys.exit("it is broken")
formula = kept["tap"] / "Formula/queuekeeper-release-check.rb"
cached = base / "queuekeeper-release-check--1.1.0.tar.gz"
if words[0] == "list": sys.exit(not kept["list"].exists())
elif words[0] == "tap": print("another/tap", "queuekeeper/release-check" if kept["tap"].exists() else "", sep="\\n")
elif words[0] == "tap-new": formula.parent.mkdir(parents=True)
elif words[0] == "untap": shutil.rmtree(kept["tap"])
elif words[0] == "--repository": print(kept["tap"])
elif words[0] == "--cache": print(base)
elif words == ["developer"]: print("Developer mode is", "enabled" if kept["developer"].exists() else "disabled")
elif words == ["developer", "off"]: kept["developer"].unlink(missing_ok=True)
elif words[0] == "uninstall": kept["list"].unlink()
elif words[0] == "install":
    kept["list"].write_text(formula.read_text())
    shutil.copy(kept["list"], base / "last.rb")
    (base / "download").write_text("")
    cached.symlink_to(base / "download")
elif words[0] == "test": kept["developer"].write_text("")
""")

    def tried(self):
        """The Homebrew commands run so far that are not about finding or removing what a try left."""
        calls = self.brewed / "calls.jsonl"
        words = [json.loads(line)[0] for line in calls.read_text().splitlines()] if calls.exists() else []
        return [w for w in words if w[0] in ("install", "trust", "test", "style", "audit")]

    def left(self):
        return sorted(p.name for p in self.brewed.iterdir() if p.name not in ("calls.jsonl", "fails", "last.rb"))

    def offered(self):
        """The release the tap's formula installs, and the subjects of the tap's commits."""
        text = self.git(self.tap, "show", f"main:{release.TAP_FORMULA}")
        return (text.partition("/tags/v")[2].partition(".tar.gz")[0],
                self.git(self.tap, "log", "--format=%s", "main").splitlines())

    def test_it_refuses_until_origin_main_holds_the_bump(self):
        err = self.refused("origin/main", "publish", "1.1.0", "--notes", str(self.notes))
        self.assertIn("does not hold the bump to 1.1.0", err)
        self.assertIn("pyproject.toml:7: version = 1.0.0, not 1.1.0", err)
        # A bump committed but not landed is not enough.
        self.assertEqual(self.step("bump", "1.1.0")[0], 0)
        self.refused("does not hold the bump", "publish", "1.1.0", "--notes", str(self.notes))
        self.assertFalse(self.notes.exists())
        self.assertEqual(self.gh(), [])

    def test_a_dry_run_drafts_the_landed_summary_and_changes_but_not_the_bump(self):
        self.land()
        main = self.git(self.repo, "rev-parse", "origin/main")
        status, out, err = self.step("publish", "1.1.0", "--notes", str(self.notes))
        self.assertEqual(status, 0, err)
        self.assertIn(f"  git tag -a v1.1.0 -m 'Queuekeeper 1.1.0' {main}\n", out)
        self.assertIn("  git push origin v1.1.0\n", out)
        self.assertIn(f"  gh release create v1.1.0 --verify-tag --title 'Queuekeeper 1.1.0' --notes-file {self.notes}\n"
                      "Before them, Homebrew installs and tests 1.1.0 on this Mac, and nothing is published if that fails.\n"
                      f"After them, the Homebrew tap at {self.tap} is updated to 1.1.0.\n", out)
        self.assertEqual(self.tried(), [])
        self.assertEqual(self.git(self.tap, "for-each-ref"), "")
        self.assertEqual(self.notes.read_text(), f"""### Summary

#{SUMMARY}

### Install

```sh
brew install vocaro/tap/queuekeeper
```

Follow the [guide](https://github.com/vocaro/queuekeeper/blob/v1.1.0/README.md#getting-started).

### Commits since v1.0.0

- Fix a wait
- Add a lane
""")
        self.assertEqual(self.gh(), [["release", "view", "v3.0.0", "--json", "body", "--jq", ".body"]])
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertEqual(self.git(self.repo, "ls-remote", "--tags", "origin", "v1.1.0"), "")

    def test_a_changelog_sections_subheadings_nest_one_level_deeper_under_summary_but_fenced_code_is_untouched(self):
        fenced = "```sh\n### not a heading\n```"
        self.land_changelog(CHANGELOG.replace(
            SUMMARY, f"### Breaking changes\n\n- A rename.\n\n### Changes\n\n- An addition.\n\n{fenced}"))
        self.land()
        status, _, err = self.step("publish", "1.1.0", "--notes", str(self.notes))
        self.assertEqual(status, 0, err)
        text = self.notes.read_text()
        self.assertTrue(text.startswith("### Summary\n\n#### Breaking changes\n\n- A rename.\n\n#### Changes\n\n"))
        self.assertIn(fenced, text)
        self.assertEqual(text.count("\n### "), 3)  # the fenced line, Install and Commits since
        self.assertIn("\n### Install\n", text)
        self.assertIn("\n### Commits since v1.0.0\n", text)

    def land_long_section(self, opening):
        """Land 1.1.0 with a changelog section as long as 3.0.0's, about 190,000 characters, that starts with opening."""
        entries = "- A lane now estimates its wait.\n" * 5800
        self.land_changelog(CHANGELOG.replace(SUMMARY, f"{opening}### Breaking changes\n\n{entries}"))
        self.land()

    def test_a_section_too_long_for_github_is_drafted_as_its_opening_and_a_link_to_the_changelog(self):
        self.land_long_section("The biggest release so far.\n\nRead [Breaking changes](#breaking-changes) first.\n\n")
        status, _, err = self.step("publish", "1.1.0", "--notes", str(self.notes))
        self.assertEqual(status, 0, err)
        changelog = "https://github.com/vocaro/queuekeeper/blob/v1.1.0/CHANGELOG.md"
        self.assertEqual(self.notes.read_text(), f"""The biggest release so far.

Read [Breaking changes]({changelog}#breaking-changes) first.

### Install

```sh
brew install vocaro/tap/queuekeeper
```

Follow the [guide](https://github.com/vocaro/queuekeeper/blob/v1.1.0/README.md#getting-started).

### Full changelog

Every change is listed in [the changelog]({changelog}).
""")

    def test_a_section_too_long_for_github_with_no_opening_needs_notes_written_by_hand(self):
        self.land_long_section("")
        self.refused("has no summary before its first ### heading", "publish", "1.1.0", "--notes", str(self.notes))
        self.assertFalse(self.notes.exists())
        self.notes.write_text("Written by hand.\n")
        status, _, err = self.step("publish", "1.1.0", "--notes", str(self.notes))
        self.assertEqual(status, 0, err)

    def refused_as_too_long(self, *yes):
        """Publishing refuses the notes for their length, having tagged and published nothing. The notes' length."""
        err = self.refused("nothing is published: the release notes at", "publish", "1.1.0", "--notes", str(self.notes),
                           *yes)
        length = len(self.notes.read_text(newline=""))
        self.assertIn(f"{self.notes} have {length:,} characters, and GitHub takes at most 125,000; pass a shorter file "
                      "with --notes", err)
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertEqual(self.git(self.repo, "ls-remote", "--tags", "origin", "v1.1.0"), "")
        self.assertNotIn(["release", "create"], [call[:2] for call in self.gh()])
        self.assertEqual(self.tried(), [])
        return length

    def test_a_draft_that_github_would_refuse_stops_it_before_it_tags(self):
        self.land_long_section("Long. " * 25_000 + "\n\n")
        for yes in ([], ["--yes"]):
            with self.subTest(yes=yes):
                self.notes.unlink(missing_ok=True)
                self.assertGreater(self.refused_as_too_long(*yes), 150_000)

    def test_a_notes_file_that_github_would_refuse_stops_it_before_it_tags(self):
        self.land()
        # GitHub counts characters, not bytes, and both characters of a Windows line ending.
        for text in ("é" * 125_001, "a" * 124_999 + "\r\n"):
            self.notes.write_text(text, newline="")
            for yes in ([], ["--yes"]):
                with self.subTest(last=text[-1], yes=yes):
                    self.assertEqual(self.refused_as_too_long(*yes), 125_001)
        self.notes.write_text("é" * 125_000)
        status, _, err = self.step("publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertEqual(status, 0, err)
        self.assertEqual(self.gh()[-1][:2], ["release", "create"])

    def test_with_yes_it_tags_the_landed_commit_pushes_the_tag_and_creates_the_release(self):
        self.land()
        main = self.git(self.repo, "rev-parse", "origin/main")
        self.notes.write_text("Edited after the dry run.\n")
        status, out, err = self.step("publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertEqual(status, 0, err)
        self.assertIn("Keeping the release notes already at", out)
        self.assertEqual(self.notes.read_text(), "Edited after the dry run.\n")
        self.assertEqual(self.git(self.repo, "cat-file", "-t", "v1.1.0"), "tag")
        self.assertEqual(self.git(self.repo, "rev-parse", "v1.1.0^{commit}"), main)
        self.assertEqual(self.git(self.repo, "tag", "-l", "--format=%(contents:subject)", "v1.1.0"), "Queuekeeper 1.1.0")
        self.assertIn("refs/tags/v1.1.0", self.git(self.repo, "ls-remote", "--tags", "origin", "v1.1.0"))
        self.assertEqual(self.gh(), [["release", "create", "v1.1.0", "--verify-tag", "--title", "Queuekeeper 1.1.0",
                                      "--notes-file", str(self.notes)]])
        self.assertEqual(self.offered(), ("1.1.0", ["queuekeeper 1.1.0"]))
        self.assertIn(f"The Homebrew tap at {self.tap} now offers 1.1.0.\n", out)
        # Once tagged, it refuses the same release again.
        self.refused("tag v1.1.0 already exists", "publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertEqual(len(self.gh()), 1)

    def test_without_a_tap_a_dry_run_says_how_to_make_it_and_yes_publishes_nothing(self):
        self.land()
        shutil.rmtree(self.tap)
        create = "`gh repo create vocaro/homebrew-tap --public`"
        status, out, err = self.step("publish", "1.1.0", "--notes", str(self.notes))
        self.assertEqual(status, 0, err)
        self.assertIn(f"Before --yes: cannot read the Homebrew tap at {self.tap}", out)
        self.assertIn(create, out)
        err = self.refused("nothing is published: cannot read the Homebrew tap", "publish", "1.1.0", "--notes",
                           str(self.notes), "--yes")
        self.assertIn(create, err)
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertNotIn(["release", "create"], [call[:2] for call in self.gh()])

    def test_yes_publishes_nothing_when_homebrew_cannot_install_test_or_accept_the_release(self):
        self.land()
        for command in ("install", "test", "style", "audit"):
            with self.subTest(command):
                (self.brewed / "fails").write_text(command)
                err = self.refused("nothing is published, since trying 1.1.0 with Homebrew failed: `brew " + command,
                                   "publish", "1.1.0", "--notes", str(self.notes), "--yes")
                self.assertIn("it is broken", err)
                self.assertEqual(self.left(), [])
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertEqual(self.git(self.repo, "ls-remote", "--tags", "origin", "v1.1.0"), "")
        self.assertNotIn(["release", "create"], [call[:2] for call in self.gh()])
        self.assertEqual(self.git(self.tap, "for-each-ref"), "")
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.refused("cannot run Homebrew", "try")

    def test_try_installs_the_landed_commit_under_another_name_and_removes_it(self):
        self.land()
        # What an interrupted try left does not stop the next one, and developer mode that was on stays on.
        (self.brewed / "installed").write_text("")
        (self.brewed / "tap").mkdir()
        (self.brewed / "developer").write_text("")
        status, out, err = self.step("try")
        self.assertEqual(status, 0, err)
        self.assertIn("Homebrew installs and runs 1.1.0.\n", out)
        name = "queuekeeper/release-check/queuekeeper-release-check"
        self.assertEqual(self.tried(), [["install", "--build-from-source", "--skip-link", name],
                                        ["trust", "--formula", name], ["test", "--force", name], ["style", name],
                                        ["audit", "--strict", name]])
        text = (self.brewed / "last.rb").read_text()
        self.assertIn("class QueuekeeperReleaseCheck < Formula", text)
        self.assertRegex(text, r'url "file://.*/queuekeeper-1\.1\.0\.tar\.gz"')
        self.assertEqual(self.left(), ["developer"])
        calls = [json.loads(line) for line in (self.brewed / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any(Path(folder).exists() for _, folder in calls))
        self.assertEqual((self.git(self.tap, "for-each-ref"), self.gh()), ("", []))

    def test_a_tap_that_publish_could_not_update_is_updated_by_the_tap_step(self):
        self.land()
        with patch.object(release, "download", side_effect=release.Refused("cannot download it")):
            err = self.refused("v1.1.0 is published, but the Homebrew tap does not offer it yet: cannot download it",
                               "publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertIn("Finish with `python3 tools/release.py tap 1.1.0`.", err)
        self.assertEqual(self.gh()[-1][:3], ["release", "create", "v1.1.0"])
        for said in ("now offers 1.1.0", "already offers 1.1.0"):
            status, out, err = self.step("tap", "1.1.0")
            self.assertEqual(status, 0, err)
            self.assertIn(said, out)
        self.assertEqual(self.offered(), ("1.1.0", ["queuekeeper 1.1.0"]))

    def test_the_tap_moves_to_a_newer_release_and_never_back_and_keeps_its_other_files(self):
        other = self.base / "other"
        self.git(self.base, "clone", "-q", str(self.tap), str(other))
        write(other, "Formula/another.rb", "class Another < Formula\nend\n")
        self.git(other, "add", ".")
        self.git(other, "commit", "-qm", "Add another")
        self.git(other, "push", "-q", "origin", "HEAD:main")
        for version in ("1.9.0", "1.10.0"): self.assertEqual(self.step("tap", version)[0], 0)
        self.refused("already offers 1.10.0, which is newer than 1.9.0", "tap", "1.9.0")
        self.assertEqual(self.offered(), ("1.10.0", ["queuekeeper 1.10.0", "queuekeeper 1.9.0", "Add another"]))
        self.assertIn("class Another", self.git(self.tap, "show", "main:Formula/another.rb"))

    def test_with_yes_it_refuses_notes_that_still_hold_the_placeholder_summary(self):
        self.land()
        self.notes.write_text(release.PLACEHOLDER)
        self.refused("still hold the placeholder summary", "publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertEqual(self.gh(), [])
        self.notes.unlink()
        status, _, err = self.step("publish", "1.1.0", "--notes", str(self.notes), "--yes")
        self.assertEqual(status, 0, err)
        self.assertIn(SUMMARY, self.notes.read_text())
        self.assertEqual(self.gh()[-1][:2], ["release", "create"])

    def test_publish_refuses_missing_and_empty_landed_sections_even_with_a_draft(self):
        self.land()
        self.notes.write_text("A kept draft.\n")
        self.land_changelog(CHANGELOG)
        self.refused("CHANGELOG.md has no 1.1.0 section", "publish", "1.1.0", "--notes", str(self.notes))
        changelog = CHANGELOG.replace(SUMMARY, "## 1.1.0 - 2026-11-25\n\n### Added")
        self.land_changelog(changelog)
        write(self.repo, "CHANGELOG.md", changelog.replace("### Added", SUMMARY))
        self.refused("the 1.1.0 section of CHANGELOG.md is empty", "publish", "1.1.0", "--notes", str(self.notes),
                     "--yes")
        self.assertEqual(self.notes.read_text(), "A kept draft.\n")
        self.assertEqual(self.git(self.repo, "tag", "--list", "v1.1.0"), "")
        self.assertEqual(self.gh(), [])

    def test_it_refuses_a_tag_that_exists_on_origin_only(self):
        self.land()
        other = self.base / "other"
        self.git(self.base, "clone", "-q", str(self.origin), str(other))
        self.git(other, "tag", "-a", "v1.1.0", "-m", "Elsewhere")
        self.git(other, "push", "-q", "origin", "v1.1.0")
        self.refused("tag v1.1.0 already exists", "publish", "1.1.0", "--notes", str(self.notes))

    def test_it_refuses_a_landed_pin_that_the_bump_missed(self):
        self.land()
        write(self.repo, "plugins/late/pyproject.toml", pyproject("queuekeeper-late", "1.1.0", "queuekeeper==1.0.0"))
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "Add a plugin")
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")
        err = self.refused("does not hold the bump to 1.1.0", "publish", "1.1.0", "--notes", str(self.notes))
        self.assertIn("plugins/late/pyproject.toml:9: pin queuekeeper reads 1.0.0, not 1.1.0", err)
        self.assertFalse(self.notes.exists())

    def test_it_refuses_a_version_other_than_the_landed_one_or_not_x_y_z(self):
        self.land()
        self.refused("does not hold the bump to 1.2.0", "publish", "1.2.0", "--notes", str(self.notes))
        self.refused("is not a version of the form X.Y.Z", "publish", "1.1", "--notes", str(self.notes))
        self.assertEqual(self.gh(), [])


class Formula(Repository):
    """The Homebrew formula of a published release (vocaro/queuekeeper#679), with an archive made here in place of
    GitHub's."""

    def test_it_names_the_published_archive_and_its_checksum(self):
        data = self.archive("1.0.0").read_bytes()
        with patch.object(release, "download", return_value=data) as download:
            status, out, err = self.step("formula", "1.0.0")
        self.assertEqual(status, 0, err)
        url = "https://github.com/vocaro/queuekeeper/archive/refs/tags/v1.0.0.tar.gz"
        download.assert_called_once_with(url)
        self.assertIn(f'  url "{url}"\n  sha256 "{hashlib.sha256(data).hexdigest()}"\n', out)
        self.assertNotRegex(out, "@[A-Z0-9]+@|template")
        self.assertTrue(out.startswith("# Queuekeeper's formula"), out[:80])
        self.assertTrue(out.endswith("end\n"))

    def test_a_local_archive_can_be_tried_before_there_is_a_release(self):
        path, output = self.archive("1.1.0"), self.base / "queuekeeper.rb"
        status, out, err = self.step("formula", "1.1.0", "--archive", str(path), "--output", str(output))
        self.assertEqual((status, out), (0, f"Wrote the formula of 1.1.0 to {output}.\n"), err)
        self.assertIn(f'url "{path.as_uri()}"', output.read_text())

    def test_archives_of_one_version_made_in_different_seconds_are_identical(self):
        """GitHub serves one archive for each release, so its stand-in may not change with the clock (#687)."""
        made = []
        for now in (1_000_000_000, 1_000_000_001):
            with patch("time.time", return_value=now): made.append(self.archive("1.0.0").read_bytes())
        self.assertEqual(*made)

    def test_it_refuses_an_archive_no_formula_can_install(self):
        self.refused("holds version 1.0.0, not 1.1.0", "formula", "1.1.0", "--archive", str(self.archive("1.0.0")))
        self.refused("runs only from a Git checkout", "formula", "1.0.0", "--archive",
                     str(self.archive("1.0.0", release.PACKAGED)))
        broken = self.base / "broken.tar.gz"
        broken.write_text("Not Found")
        self.refused("cannot read the archive", "formula", "1.0.0", "--archive", str(broken))
        with patch.object(release.urllib.request, "urlopen", side_effect=release.urllib.error.URLError("404")):
            self.refused("cannot download https://github.com/vocaro/queuekeeper/", "formula", "1.0.0")


if __name__ == "__main__":
    unittest.main()
