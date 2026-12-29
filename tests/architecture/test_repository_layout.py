"""The top level, doc/ and the whole tree hold only what belongs there: documentation is in the two guides, and evidence
is on its issue rather than in the repository (AGENTS.md, "Keep the repository tidy")."""
from pathlib import Path
import subprocess
import unittest

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import docs

ROOT = Path(__file__).resolve().parents[2]
TOP = {".claude", ".github", ".gitignore", "AGENTS.md", "CHANGELOG.md", "LICENSE", "NOTICE", "README.md",
       "THIRD_PARTY_NOTICES.md", "assets", "bin", "doc", "plugins", "pyproject.toml", "queuekeeper-workspace.json",
       "queuekeeper.json", "scripts", "src", "tests", "tools"}
DOCUMENTS = {"doc/developer_guide.md", "doc/related_tools.md", "doc/user_guide.md"}
# Outside the folders `qk docs check` reads.
COMMUNITY = [".github/CONTRIBUTING.md", ".github/SECURITY.md"]


def problems(names):
    """What is out of place among names, the paths of a checkout's files, as lines that say what to do."""
    found = [f"{top} is new at the top level: put it in an existing folder"
             for top in sorted({name.partition("/")[0] for name in names} - TOP)]
    found += [f"{name} is new under doc/: put documentation in the user guide or the developer guide"
              for name in sorted(names) if name.startswith("doc/") and name not in DOCUMENTS]
    found += [f"{name} is in an evidence folder: put evidence on the issue it belongs to"
              for name in sorted(names) if "evidence" in name.lower().split("/")[:-1]]
    return found


class RepositoryLayout(unittest.TestCase):
    def test_every_file_is_where_it_belongs(self):
        # A new file counts before its first `git add`, and one deleted from the working tree no longer does.
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                                capture_output=True, text=True, check=True)
        names = {name for name in listed.stdout.split("\0") if name and (ROOT / name).exists()}
        self.assertEqual(problems(names), [])
        self.assertEqual(TOP - {name.partition("/")[0] for name in names}, set(), "gone: remove them from TOP")
        self.assertEqual(DOCUMENTS - names, set(), "gone: remove them from DOCUMENTS")

    def test_a_stray_file_is_named(self):
        self.assertEqual([line.split()[0] for line in problems(
            {"README.md", "doc/user_guide.md", "src/python/queuekeeper/failure_evidence.py",
             "schemas/a.json", "doc/isolation.md", "tests/evidence/run.json"})],
            ["schemas", "doc/isolation.md", "tests/evidence/run.json"])

    def test_the_community_files_have_no_broken_links(self):
        self.assertEqual(docs.check(ROOT, COMMUNITY), [])


if __name__ == "__main__":
    unittest.main()
