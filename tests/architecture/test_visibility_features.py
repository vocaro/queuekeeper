"""A visibility feature is found by what it declares, in a checkout and installed alike, and the checks of what a UI
imports and of what a release rewrites take the features from the workspace, never from a list of them
(vocaro/queuekeeper#610; doc/developer_guide.md, "Writing a feature")."""
import importlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import checkout, visibility
from test_support import boundaries

ROOT = Path(__file__).resolve().parents[2]
GROUP = "queuekeeper.visibility"
MANIFEST = "queuekeeper-workspace.json"
FIX = (f'give the component "visibility": NAME in {MANIFEST} and NAME = "PACKAGE" under '
       f'[project.entry-points."{GROUP}"] in its pyproject.toml (doc/developer_guide.md, "Writing a feature")')


def mismatches(root):
    """A line for each feature that a checkout at root and its installed distributions would not find alike: the
    manifest's visibility name and package against the pyproject.toml's entry point, in each folder under plugins/."""
    workspace = json.loads((root / MANIFEST).read_text())
    owners = {(root / item["source"]).parent: name for name, item in workspace.items()}
    found, names = [], {}
    for folder in sorted({*owners, *(path for path in (root / "plugins").iterdir() if path.is_dir())}):
        where = folder.relative_to(root).as_posix()
        metadata = folder / "pyproject.toml"
        declared = (tomllib.loads(metadata.read_text())["project"].get("entry-points", {}).get(GROUP, {})
                    if metadata.is_file() else {})
        component = owners.get(folder)
        name = workspace.get(component, {}).get("visibility")
        if name: names.setdefault(name, []).append(component)
        wanted = {name: component} if name else {}
        if component is None:
            if declared or folder.name.startswith("visibility-"):
                found.append(f"{where} is not in {MANIFEST}, so a checkout cannot find its feature: {FIX}")
        elif declared != wanted:
            found.append(f"{where}/pyproject.toml declares the features {declared}, and {MANIFEST} gives {wanted}: "
                         f"{FIX}")
        elif folder.name.startswith("visibility-") and not name:
            found.append(f"{where} declares no feature: {FIX}")
    found.extend(f"{MANIFEST} gives the feature {name} to {' and '.join(each)}: each needs a name of its own"
                 for name, each in names.items() if len(each) > 1)
    return found


def write(root, path, text):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


# A feature no list in this repository names.
NAME, PACKAGE, FOLDER = "synthetic", "queuekeeper_synthetic", "plugins/visibility-synthetic"
COMPONENT = {"source": f"{FOLDER}/src", "tests": "tests/visibility", "requires": [], "visibility": NAME,
             "distribution": "queuekeeper-visibility-synthetic"}
CORE_PROJECT = '[project]\nname = "queuekeeper"\nversion = "1.0.0"\n'
PROJECT = ('[project]\nname = "queuekeeper-visibility-synthetic"\nversion = "1.0.0"\n'
           f'dependencies = ["queuekeeper==1.0.0"]\n\n[project.entry-points."{GROUP}"]\n{NAME} = "{PACKAGE}"\n')
SOURCE = ('"""Shows nothing, for a test."""\nfrom queuekeeper import plugins, views\n\n\ndef register():\n'
          f'    plugins.COMMANDS["{NAME}"] = ("nothing", lambda argv, project: 0)\n')


class SyntheticTree(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = {PACKAGE: COMPONENT}
        write(self.root, MANIFEST, json.dumps(self.workspace))
        write(self.root, "pyproject.toml", CORE_PROJECT)
        write(self.root, f"{FOLDER}/pyproject.toml", PROJECT)
        write(self.root, f"{FOLDER}/src/{PACKAGE}/__init__.py", SOURCE)


class Declarations(SyntheticTree):
    def test_the_checkout_and_the_distributions_name_the_same_features(self):
        found = mismatches(ROOT)
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_a_feature_declared_alike_passes(self):
        self.assertEqual(mismatches(self.root), [])

    def test_each_way_the_two_declarations_can_differ_is_named(self):
        entry = f'{NAME} = "{PACKAGE}"'
        for label, manifest, project, said in [
                ("another name", None, PROJECT.replace(entry, f'other = "{PACKAGE}"'), "'other'"),
                ("another module", None, PROJECT.replace(entry, f'{NAME} = "{PACKAGE}.web"'), f"{PACKAGE}.web"),
                ("no entry point", None, PROJECT.split("\n[project.entry-points")[0], "declares the features {}"),
                ("no role", {key: value for key, value in COMPONENT.items() if key != "visibility"}, None,
                 "gives {}"),
                ("not listed", False, None, "is not in queuekeeper-workspace.json")]:
            with self.subTest(label):
                workspace = {} if manifest is False else {PACKAGE: manifest or COMPONENT}
                write(self.root, MANIFEST, json.dumps(workspace))
                write(self.root, f"{FOLDER}/pyproject.toml", project or PROJECT)
                [line] = mismatches(self.root)
                self.assertIn(said, line)
                self.assertIn("Writing a feature", line)

    def test_two_components_may_not_share_a_name(self):
        write(self.root, MANIFEST, json.dumps({PACKAGE: COMPONENT, "queuekeeper_twin": {
            **COMPONENT, "source": "plugins/visibility-twin/src"}}))
        write(self.root, "plugins/visibility-twin/pyproject.toml",
              PROJECT.replace(f'"{PACKAGE}"', '"queuekeeper_twin"'))
        [line] = mismatches(self.root)
        self.assertIn(f"gives the feature {NAME} to {PACKAGE} and queuekeeper_twin", line)


class NewFeature(SyntheticTree):
    """A feature added by its own files and its workspace entry alone is discovered, held to the views and released."""

    def discovered(self, path, **patches):
        with patch.object(sys, "path", [str(path), *sys.path]), patch.multiple(checkout, **patches):
            importlib.invalidate_caches()
            return visibility.available().get(NAME), visibility.described(NAME)

    def test_a_checkout_discovers_it_by_its_workspace_entry(self):
        real = checkout.components
        with patch.object(visibility, "entry_points", return_value=[]):
            found = self.discovered(self.root / COMPONENT["source"], components=lambda: real(self.root))
        self.assertEqual(found, (PACKAGE, "Shows nothing, for a test."))

    def test_an_installed_distribution_is_discovered_by_its_entry_point(self):
        site = self.root / "site"
        project = tomllib.loads(PROJECT)["project"]
        info = f"site/{PACKAGE}-{project['version']}.dist-info"
        write(self.root, f"{info}/METADATA", f"Name: {project['name']}\n")
        write(self.root, f"{info}/entry_points.txt", f"[{GROUP}]\n" + "".join(
            f"{key} = {value}\n" for key, value in project["entry-points"][GROUP].items()))
        write(self.root, f"site/{PACKAGE}/__init__.py", SOURCE)
        # An installed Queuekeeper has no workspace manifest.
        self.assertEqual(self.discovered(site, components=dict), (PACKAGE, "Shows nothing, for a test."))

    def test_its_imports_are_held_to_the_views_without_being_listed(self):
        self.assertEqual(boundaries.ui_reads(self.root, self.workspace), {})
        write(self.root, f"{FOLDER}/src/{PACKAGE}/read.py",
              "from queuekeeper import merge_queue, plugins\nplugins.DEVICES.observations()\n")
        self.assertEqual(boundaries.ui_reads(self.root, self.workspace),
                         {f"{PACKAGE}.read": ["queuekeeper.merge_queue", "queuekeeper.plugins.DEVICES"]})

    def test_a_release_rewrites_its_version_without_its_being_listed(self):
        spec = importlib.util.spec_from_file_location("release", ROOT / "tools/release.py")
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        found, problems = release.survey(release.WorkingTree(self.root))
        self.assertEqual(problems, [])
        self.assertCountEqual([reference.path for reference in found if reference.label == "version"],
                              boundaries.pyprojects(self.workspace))
        write(self.root, f"{FOLDER}/pyproject.toml", PROJECT.replace('version = "1.0.0"', 'version = "1.0.1"'))
        self.assertEqual(release.survey(release.WorkingTree(self.root))[1],
                         [f"{FOLDER}/pyproject.toml:3: version reads 1.0.1, not 1.0.0"])


if __name__ == "__main__":
    unittest.main()
