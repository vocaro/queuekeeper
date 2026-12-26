"""The links out of the guides the plugins ship, which `qk docs check` does not read by default (vocaro/queuekeeper#609)."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # first, as every test module
from queuekeeper import config, docs

ROOT = Path(__file__).resolve().parents[2]
LANE = "package-guides"


def guides(root):
    """Each Markdown file in the folder of a plugin that queuekeeper-workspace.json lists, as a path from root."""
    workspace = json.loads((root / "queuekeeper-workspace.json").read_text())
    folders = {(root / entry["source"]).parent for entry in workspace.values()}
    return sorted(path.relative_to(root).as_posix() for folder in folders for path in folder.rglob("*.md")
                  if not any(part.startswith(".") or part in ("node_modules", "build") or part in docs.VENDORED
                             for part in path.relative_to(folder).parts))


def problems(root):
    """Each missing package guide and each broken link or anchor of the guides there are.

    Every package has a README.md beside its modules, except a visibility feature, which the README and user
    guide describe under Visibility features; one it does ship is checked like any other."""
    workspace = json.loads((root / "queuekeeper-workspace.json").read_text())
    required = (f"{entry['source']}/{package}/README.md" for package, entry in workspace.items()
                if "visibility" not in entry)
    missing = [f"{name} is missing: every package but a visibility feature ships a guide"
               for name in required if not (root / name).is_file()]
    found = guides(root)
    return missing + (docs.check(root, found) if found else [])


def unrouted(root, project):
    """Each guide, or file a guide links to, whose docs-only change would skip this module."""
    reached = {name: name for name in guides(root)}
    for name in guides(root):
        for link in re.findall(r"\]\(([^\s)#?]+)", docs.without_code((root / name).read_text())):
            target = ((root / name).parent / link).resolve()
            if "://" not in link and target.is_relative_to(root.resolve()):
                reached.setdefault(target.relative_to(root.resolve()).as_posix(), name)
    return [f"{path} (reached from {name}): a docs-only change to it skips the check of packaged guides; "
            f"add the {LANE} lane to its queue.unread.paths entry in queuekeeper.json"
            for path, name in sorted(reached.items())
            if config.unread(project, path) and LANE not in config.unread_named(project, [path])]


class PackageGuides(unittest.TestCase):
    def test_the_guides_links_and_commands_hold(self):
        found = guides(ROOT)
        self.assertIn("plugins/mcp/src/queuekeeper_mcp/README.md", found)
        self.assertIn("plugins/visibility-claude-pane/claude-pane/README.md", found)
        self.assertEqual(problems(ROOT), [])
        # The command, which also checks each `qk WORD` against the commands there are.
        checked = subprocess.run([sys.executable, str(ROOT / "scripts/qk"), "docs", "check", *found], cwd=ROOT,
                                 capture_output=True, text=True, timeout=host_isolation.stretched(30))
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

    def test_a_broken_link_or_missing_guide_is_reported_and_a_correct_link_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "queuekeeper-workspace.json").write_text(json.dumps({
                "queuekeeper_new": {"source": "plugins/new/src"},
                "queuekeeper_other": {"source": "plugins/other/src"},
                "queuekeeper_quiet": {"source": "plugins/visibility-quiet/src", "visibility": "quiet"}}))
            (root / "doc").mkdir()
            (root / "doc/guide.md").write_text("# Guide\n\n## Kept\n")
            guide = root / "plugins/new/src/queuekeeper_new/README.md"
            guide.parent.mkdir(parents=True)
            missing = ("plugins/other/src/queuekeeper_other/README.md is missing: every package but a visibility "
                       "feature ships a guide")
            guide.write_text("[fine](../../../../doc/guide.md#kept)\n")
            self.assertEqual(problems(root), [missing])
            for link, said in (("../../../../doc/guide.md#renamed", "missing anchor"),
                               ("../other/README.md", "missing link")):
                with self.subTest(link=link):
                    guide.write_text(f"[broken]({link})\n")
                    self.assertEqual(problems(root), [missing, f"{guide}: {said}: {link}"])

    def test_a_docs_only_change_to_a_guide_or_its_targets_runs_this_module(self):
        project = config.load(ROOT)
        self.assertEqual(unrouted(ROOT, project), [])
        self.assertIn(__name__.rpartition(".")[2], " ".join(project["lanes"][LANE]["command"]))
        # Without the lane, a heading renamed in a document the guides link to would land unchecked.
        paths = {path: value for path, value in project["queue"]["unread"]["paths"].items()
                 if path != "doc/user_guide.md"}
        paths["doc/user_guide.md"] = "no lane reads it"
        altered = {**project, "queue": {**project["queue"], "unread": {"paths": paths}}}
        self.assertIn("doc/user_guide.md (reached from plugins/", " ".join(unrouted(ROOT, altered)))


if __name__ == "__main__":
    unittest.main()
