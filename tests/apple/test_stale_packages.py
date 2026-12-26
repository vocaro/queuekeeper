import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import host_isolation
from host_isolation import stretched
from queuekeeper import offload_host, remote
from queuekeeper_apple import shims, stale_packages


class Forget(unittest.TestCase):
    """What the merge queue clears in a checkout it moved (plugins.CHECKOUT_MOVED)."""

    def test_only_the_package_state_that_names_an_old_path_goes(self):
        # As example-project's suite-root failed on 2026-11-02: its moved .build named ~/Development/example-project-queue (#114).
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="forget-"))).resolve()
        old, checkout = base / "project-queue", base / "checkout"
        stale = (".build", "app/.build/check-app/SourcePackages", ".build/DerivedData/ios-tests/SourcePackages")
        for folder in stale:
            (checkout / folder).mkdir(parents=True)
            (checkout / folder / "workspace-state.json").write_text(json.dumps({"path": str(old / folder / "checkouts")}))
        kept = ("debug/product", "DerivedData/ios-tests/Build/product")
        for name in ("artifacts/bundle/info.json", "checkouts/tokenizers/Package.swift", "repositories/tokenizers/HEAD", *kept):
            (checkout / ".build" / name).parent.mkdir(parents=True, exist_ok=True)
            (checkout / ".build" / name).write_text("built\n")
        # A package resolved at the new path keeps its state.
        current = checkout / "Packages/Reader/.build"
        (current / "artifacts").mkdir(parents=True)
        (current / "workspace-state.json").write_text(json.dumps({"path": str(current)}))
        self.assertCountEqual(stale_packages.forget(checkout, {str(old)}), [checkout / folder for folder in stale])
        for name in stale_packages.PACKAGE_STATE: self.assertFalse((checkout / ".build" / name).exists(), name)
        for folder in stale[1:]: self.assertFalse((checkout / folder).exists(), folder)
        for name in kept: self.assertEqual((checkout / ".build" / name).read_text(), "built\n")
        self.assertTrue((current / "workspace-state.json").exists())
        self.assertTrue((current / "artifacts").exists())
        self.assertEqual(stale_packages.forget(checkout, {str(old)}), [])


class MovedCheckout(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory(prefix="stale-packages-"))
        self.home = Path(home).resolve()
        self.farm = self.home / remote.ROOT
        self.old_farm = self.home / offload_host.EARLIER_ROOT
        self.checkout = self.farm / "checkouts/Example/2/Example"
        self.old = self.old_farm / "checkouts/Example/2/Example"
        self.state = self.checkout / ".build/derived/SourcePackages/workspace-state.json"
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.runs = self.home / "runs"
        for tool in ("xcodebuild", "swift"):
            host_isolation.executable(self.tools / tool, '#!/bin/sh\n'
                'echo ran >> "$FIXTURE_RUNS"\n'
                'if [ -n "$FIXTURE_NEW_STATE" ]; then\n'
                '  [ ! -e "$FIXTURE_NEW_STATE" ] || exit 86\n'
                '  mkdir -p "$(dirname "$FIXTURE_NEW_STATE")"\n'
                '  echo "{}" > "$FIXTURE_NEW_STATE"\n'
                'fi\n'
                'if [ "$FIXTURE_STATUS" -ne 0 ]; then echo "error: missing dependency" >&2; fi\n'
                'exit "$FIXTURE_STATUS"\n')

    def state_at(self, state, path):
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"object": {"artifacts": [{"packageRef": {"location": str(path)}}]}}))

    def git(self, *arguments):
        subprocess.run(["git", *arguments], cwd=self.checkout, check=True, capture_output=True,
                       timeout=stretched(30))

    def use_ignored_build(self):
        self.checkout.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q")
        (self.checkout / ".gitignore").write_text("/.build/\n")

    def wrapped(self, tool, *arguments, status=65, scratch_override="", dispatched=False, new_state=""):
        variables = shims.environment({**os.environ, "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.tools), os.environ.get("PATH", os.defpath)]),
            "FIXTURE_RUNS": str(self.runs), "FIXTURE_STATUS": str(status),
              "SWIFTPM_BUILD_DIR": scratch_override, remote.DISPATCHER: "sending-mac" if dispatched else "",
              "FIXTURE_NEW_STATE": str(new_state)}, self.checkout)
        return subprocess.run([str(shims.SHIMS / tool), *arguments], cwd=self.checkout,
                              env=variables, capture_output=True, text=True, timeout=stretched(60))

    def test_a_failed_xcode_build_names_the_old_checkout_even_through_the_farm_link(self):
        self.state_at(self.state, self.old / "Dependency")
        self.old_farm.symlink_to(self.farm)
        self.assertEqual(self.old.resolve(), self.checkout)
        before = self.state.read_bytes()
        finished = self.wrapped("xcodebuild", "build", "-derivedDataPath", ".build/derived")
        self.assertEqual(finished.returncode, 65, finished.stderr)
        self.assertIn(f"{stale_packages.NOTICE}: {self.state} still names the checkout at {self.old}", finished.stderr)
        self.assertEqual(self.runs.read_text().splitlines(), ["ran"])
        self.assertEqual(self.state.read_bytes(), before)

    def test_a_failed_swift_build_reads_its_explicit_scratch_state(self):
        state = self.checkout / ".build/release/workspace-state.json"
        self.state_at(state, self.old / "Dependency")
        finished = self.wrapped("swift", "test", "--scratch-path=.build/release")
        self.assertEqual(finished.returncode, 65, finished.stderr)
        self.assertIn(f"{stale_packages.NOTICE}: {state}", finished.stderr)
        self.assertTrue(state.is_file())
        overridden = self.wrapped("swift", "test", "--scratch-path=.build/release", scratch_override=".build/other")
        self.assertNotIn(stale_packages.NOTICE, overridden.stderr)

    def test_xcode_prefers_explicit_source_packages_to_derived_data(self):
        self.state_at(self.state, self.old / "Dependency")
        explicit = self.checkout / ".build/packages/workspace-state.json"
        self.state_at(explicit, self.checkout / "Dependency")
        arguments = ("build", "-derivedDataPath", ".build/derived", "-clonedSourcePackagesDirPath", ".build/packages")
        self.assertNotIn(stale_packages.NOTICE, self.wrapped("xcodebuild", *arguments).stderr)
        self.state_at(explicit, self.old / "Dependency")
        self.assertIn(f"{stale_packages.NOTICE}: {explicit}", self.wrapped("xcodebuild", *arguments).stderr)

    def test_success_and_unrelated_or_unreadable_package_state_do_not_warn(self):
        self.state_at(self.state, self.old / "Dependency")
        arguments = ("build", "-derivedDataPath", ".build/derived")
        finished = self.wrapped("xcodebuild", *arguments, status=0)
        self.assertEqual(finished.returncode, 0)
        self.assertNotIn(stale_packages.NOTICE, finished.stderr)
        for path in (self.checkout / "Dependency", self.home / "sibling/Dependency",
                     self.old.parent / "Example-sibling/Dependency", self.old.parent.parent / "1/Example/Dependency"):
            with self.subTest(path=path):
                self.state_at(self.state, path)
                finished = self.wrapped("xcodebuild", *arguments)
                self.assertEqual(finished.returncode, 65, finished.stderr)
                self.assertNotIn(stale_packages.NOTICE, finished.stderr)
        self.state.write_text("{")
        self.assertNotIn(stale_packages.NOTICE, self.wrapped("xcodebuild", *arguments).stderr)

    def test_package_state_outside_the_checkout_is_passed_over(self):
        outside = self.home / "other/workspace-state.json"
        self.state_at(outside, self.old / "Dependency")
        self.state_at(self.state, self.checkout / "Dependency")
        self.state.unlink()
        self.state.symlink_to(outside)
        before = outside.read_bytes()
        finished = self.wrapped("xcodebuild", "build", "-derivedDataPath", ".build/derived")
        self.assertEqual(finished.returncode, 65, finished.stderr)
        self.assertNotIn(stale_packages.NOTICE, finished.stderr)
        self.assertEqual(outside.read_bytes(), before)

    def test_dispatched_builds_recreate_moved_caches_at_the_original_paths(self):
        self.use_ignored_build()
        self.old_farm.symlink_to(self.farm)
        swift_state = self.checkout / ".build/release/workspace-state.json"
        for tool, arguments, state, cache in (
            ("xcodebuild", ("test", "-derivedDataPath", ".build/derived"), self.state, self.state.parent.parent),
            ("swift", ("test", "--scratch-path=.build/release"), swift_state, swift_state.parent),
        ):
            with self.subTest(tool=tool):
                self.state_at(state, self.old / "Dependency")
                old_state = state.read_bytes()
                product = cache / ("Build/build-product" if tool == "xcodebuild" else "build-product")
                product.parent.mkdir(parents=True, exist_ok=True)
                product.write_text("built under the previous path")
                if tool == "xcodebuild": (cache / "project.yml").write_text("a generated input")
                finished = self.wrapped(tool, *arguments, status=0, dispatched=True, new_state=state)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                self.assertIn(stale_packages.REFRESH, finished.stderr)
                self.assertEqual(state.read_text(), "{}\n")
                preserved, = cache.parent.glob(f".{cache.name}.old-farm-*/{cache.name}")
                self.assertEqual((preserved / state.relative_to(cache)).read_bytes(), old_state)
                self.assertEqual((preserved / product.relative_to(cache)).read_text(), "built under the previous path")
                if tool == "xcodebuild":
                    # A project input kept beside the derived data stays where the build will look for it.
                    self.assertEqual((cache / "project.yml").read_text(), "a generated input")
                    self.assertFalse((preserved / "project.yml").exists())
        self.assertEqual(self.runs.read_text().splitlines(), ["ran", "ran"])

    def test_only_a_dispatched_build_of_an_ignored_untracked_cache_refreshes_it(self):
        self.use_ignored_build()
        self.state_at(self.state, self.old / "Dependency")
        regular = ("build", "-derivedDataPath", ".build/derived")
        calls = [
            (regular, False),
            (("test-without-building", *regular[1:]), True),
            (regular + ("-clonedSourcePackagesDirPath", ".build/derived/SourcePackages"), True),
        ]
        for arguments, dispatched in calls:
            with self.subTest(arguments=arguments, dispatched=dispatched):
                finished = self.wrapped("xcodebuild", *arguments, status=0, dispatched=dispatched)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                self.assertTrue(self.state.is_file())
                self.assertNotIn(stale_packages.REFRESH, finished.stderr)
        self.git("add", "-f", str(self.state.relative_to(self.checkout)))
        finished = self.wrapped("xcodebuild", *regular, status=0, dispatched=True)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertTrue(self.state.is_file())
        self.assertNotIn(stale_packages.REFRESH, finished.stderr)

    def test_a_dispatched_build_keeps_healthy_unreadable_and_linked_caches(self):
        self.use_ignored_build()
        regular = ("build", "-derivedDataPath", ".build/derived")
        for contents in (json.dumps({"path": str(self.checkout / "Dependency")}), "{"):
            self.state.parent.mkdir(parents=True, exist_ok=True)
            self.state.write_text(contents)
            finished = self.wrapped("xcodebuild", *regular, status=0, dispatched=True)
            self.assertEqual(finished.returncode, 0, finished.stderr)
            self.assertEqual(self.state.read_text(), contents)
            self.assertNotIn(stale_packages.REFRESH, finished.stderr)
        foreign = self.home / "foreign/SourcePackages/workspace-state.json"
        self.state_at(foreign, self.old / "Dependency")
        alias = self.checkout / ".build/linked"
        alias.symlink_to(foreign.parent.parent)
        finished = self.wrapped("xcodebuild", "build", "-derivedDataPath", ".build/linked",
                                status=0, dispatched=True)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertTrue(foreign.is_file())
        self.assertNotIn(stale_packages.REFRESH, finished.stderr)
