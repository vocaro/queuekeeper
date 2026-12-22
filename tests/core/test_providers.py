"""The toolkit's own providers are found where the toolkit is, whatever a project puts on the way (queuekeeper.providers).

Every provider here is synthetic, in a toolkit of its own. A decoy of the same package raises or records that it ran.
"""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import (environment_doctor, environment_views, farm_restart, farm_vm, isolated_execution as execution,
                         isolation, isolation_receipts, offload_host as host, providers, recovery, remote)
from test_support.environments import HERE, lane, reading

PACKAGE = providers.PACKAGE
PROOF = {"action": "restart", "parentId": "PARENT", "profile": "books", "journalId": "a" * 64,
         "restartIdentity": {"volume": "synthetic"}}
FILES = {
    "__init__.py": "",
    "clean_users.py": "def available(): return 'own users'\n",
    "tart_attempt.py": "def available(): return 'own tart'\n",
    "tart_host.py": "",
    "tart_baseline.py": f"import json\nprint(json.dumps({PROOF!r}))\n",
    "readiness.py": "",
    "keychain.py": "def restart_check(): return {'keychain': {'status': 'unlocked'}}\n",
}


def write(folder, files):
    package = folder / PACKAGE
    package.mkdir(parents=True)
    for name, source in files.items(): (package / name).write_text(source)
    return package


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.toolkit = self.base / "toolkit"
        self.source = self.toolkit / "plugins/mac-desktop/src"
        self.own = write(self.source, FILES)
        self.manifest({PACKAGE: {"source": "plugins/mac-desktop/src"}})
        # The decoy stands where a project's plugin path, its current directory or its PYTHONPATH would put one.
        self.decoy = self.base / "project"
        self.ran = self.base / "decoy-ran"
        trap = f"open({str(self.ran)!r}, 'a').write(__name__ + '\\n')\nraise SystemExit('the decoy provider ran')\n"
        write(self.decoy, {name: trap for name in FILES})
        self.enterContext(patch.object(providers, "TOOLKIT", self.toolkit))
        self.enterContext(patch.object(sys, "path", [str(self.source), *sys.path]))
        self.enterContext(patch.dict(sys.modules))
        self.forget()

    def manifest(self, value):
        (self.toolkit / "queuekeeper-workspace.json").write_text(json.dumps(value))

    def forget(self):
        for name in [name for name in sys.modules if name.split(".")[0] == PACKAGE]: del sys.modules[name]
        importlib.invalidate_caches()

    def shadow(self):
        """As plugins.load does for a project's "path": ahead of everything else."""
        sys.path.insert(0, str(self.decoy))
        self.forget()


class Selection(Fixture):
    def test_each_provider_comes_from_the_toolkit(self):
        self.assertEqual(execution.provider_for("users"), "own users")
        self.assertEqual(execution.provider_for("tart"), "own tart")
        self.assertEqual(providers.tart_setup_program(), self.own / "tart_host.py")
        self.assertEqual(providers.readiness_program(), self.own / "readiness.py")

    def test_a_projects_import_path_cannot_supply_a_provider(self):
        self.shadow()
        self.assertEqual(execution.provider_for("users"), "own users")
        # The import path gives another package, so the adapter that must be imported as a member of it is refused.
        self.assertIsNone(execution.provider_for("tart"))
        self.assertEqual(providers.tart_setup_program(), self.own / "tart_host.py")
        self.assertEqual(providers.readiness_program(), self.own / "readiness.py")
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_a_package_already_imported_from_elsewhere_is_refused(self):
        self.shadow()
        (self.decoy / PACKAGE / "__init__.py").write_text("")
        importlib.import_module(PACKAGE)
        sys.path.remove(str(self.decoy))
        self.assertIsNone(execution.provider_for("tart"))
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_a_submodule_from_another_folder_is_refused_before_it_runs(self):
        package = importlib.import_module(PACKAGE)
        package.__path__ = [str(self.decoy / PACKAGE)]
        self.assertIsNone(execution.provider_for("tart"))
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_only_the_two_provider_names_select_anything(self):
        for word in ("", "clean_users", "clean-user", "users/../tart_attempt", str(self.decoy), None, ["tart"]):
            with self.subTest(word=word): self.assertIsNone(execution.provider_for(word))

    def test_the_environment_cannot_move_the_toolkit(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_ROOT": str(self.decoy), "PYTHONPATH": str(self.decoy),
                                     "QUEUEKEEPER_CHECKOUTS_DIR": str(self.decoy)}):
            self.assertEqual(providers.installation(), self.own)
            self.assertEqual(execution.provider_for("users"), "own users")
            self.assertNotIn(str(self.decoy), providers.child_path().split(os.pathsep))

    def test_missing_and_mismatched_installations_give_no_provider(self):
        self.shadow()
        for name, value in [("a composition without the package", {"queuekeeper_unity": {"source": "plugins/unity/src"}}),
                            ("a folder the manifest names and the toolkit lacks", {PACKAGE: {"source": "gone"}})]:
            with self.subTest(name):
                self.manifest(value)
                for provider in providers.ADAPTERS: self.assertIsNone(execution.provider_for(provider))
                for find in (providers.installation, providers.tart_setup_program, providers.child_path):
                    with self.assertRaises(ModuleNotFoundError): find()
                self.assertIsNone(providers.readiness_program())
        self.manifest({PACKAGE: {"source": "plugins/mac-desktop/src"}})
        for name in FILES:
            if name != "__init__.py": (self.own / name).unlink()
        for provider in providers.ADAPTERS: self.assertIsNone(execution.provider_for(provider))
        self.assertIsNone(providers.tart_setup_program())
        self.assertIsNone(providers.readiness_program())
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_an_installed_toolkit_takes_only_the_package_beside_its_core(self):
        (self.toolkit / "queuekeeper-workspace.json").unlink()
        with patch.object(providers, "CORE", self.source):
            self.assertEqual(providers.installation(), self.own)
            self.assertEqual(providers.tart_setup_program(), self.own / "tart_host.py")
            # An installed Queuekeeper offers no lifecycle adapter.
            for provider in providers.ADAPTERS: self.assertIsNone(execution.provider_for(provider))
            self.shadow()
            with self.assertRaisesRegex(ModuleNotFoundError, "no queuekeeper_mac_desktop of its own"):
                providers.installation()
        self.assertFalse(self.ran.exists(), "a decoy provider ran")


class Processes(Fixture):
    """The separate provider processes, started for real under a project's current directory and PYTHONPATH."""
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.decoy)
        self.enterContext(patch.dict(os.environ, {"PYTHONPATH": str(self.decoy)}))

    def test_the_restart_proof_runs_the_toolkits_setup_module(self):
        self.assertEqual(farm_restart.setup_proof("PARENT", "books"),
                         {"journalId": "a" * 64, "identity": {"volume": "synthetic"}})
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_the_keychain_check_runs_the_toolkits_module(self):
        console = {"login": 1, "user": "pilot", "uid": os.getuid(), "state": "unlocked"}
        with patch.object(farm_restart, "console", return_value=console), \
                patch.object(farm_restart, "check_return"), patch.object(farm_restart, "boot", return_value="boot"), \
                patch.object(farm_restart.pwd, "getpwuid", return_value=type("User", (), {"pw_name": "pilot"})), \
                patch.object(farm_restart.host, "foreground", return_value={"problems": []}), \
                patch.object(farm_restart.host, "memory_level", return_value=1), \
                patch.object(farm_restart.os, "getloadavg", return_value=(0, 0, 0)):
            found = farm_restart.ready({}, {"account": "pilot", "uid": os.getuid()})
        self.assertEqual(found["keychain"], "unlocked")
        self.assertFalse(self.ran.exists(), "a decoy provider ran")

    def test_local_tart_setup_starts_the_toolkits_program_without_an_inherited_import_path(self):
        seen = []
        def run(words, **options):
            seen.append((words, options))
            raise subprocess.SubprocessError
        args = type("Args", (), {"profile": "books", "parent_id": None, "recover_setup": False, "from_ipsw": None,
                                 "from_template": None, "prepare_template": None, "prepare_runner": None,
                                 "prepare_bootstrap": None, "install_tart": False, "network": None, "apply": None})()
        with patch.object(host, "environment_operator"), patch.object(farm_vm.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(ValueError, "did not confirm"):
            farm_vm.setup({"name": "here", "id": "PARENT", "ssh": None}, args)
        (words, options), = seen
        self.assertEqual(words[1], str(self.own / "tart_host.py"))
        self.assertNotIn("PYTHONPATH", options["env"])


class SharedMapping(unittest.TestCase):
    """Every reader of a lane kind's provider takes it from providers.BY_KIND."""
    def test_the_mapping_is_the_isolation_kinds_and_their_providers(self):
        self.assertEqual(providers.BY_KIND, {"clean-user": "users", "clean-vm": "tart"})
        self.assertEqual(isolation.KINDS, ("clean-user", "clean-vm"))
        self.assertEqual(set(providers.ADAPTERS), set(providers.BY_KIND.values()))

    def test_importing_it_loads_no_provider(self):
        code = ("import sys; from queuekeeper import providers, recovery, isolation; "
                f"sys.exit(any(name.startswith({PACKAGE!r}) for name in sys.modules))")
        self.assertEqual(subprocess.run([sys.executable, "-c", code],
                                        env=host_isolation.reduced(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
                                        cwd="/").returncode, 0)

    def test_every_consumer_follows_the_shared_mapping(self):
        for swapped in (False, True):
            mapping = {"clean-user": "tart", "clean-vm": "users"} if swapped else dict(providers.BY_KIND)
            with patch.dict(providers.BY_KIND, mapping):
                for kind, provider in mapping.items():
                    with self.subTest(kind=kind, provider=provider): self.follows(kind, provider)

    def follows(self, kind, provider):
        request = isolation.Requirement(kind, "books")
        # recovery.py
        command = recovery.isolated_doctor({"requested": str(request), "physicalHost": "worker"})
        self.assertEqual(command[command.index("--provider") + 1], provider)
        # environment_views.py, both the command and the waiters a gate looks among
        with patch.object(environment_doctor, "command", side_effect=lambda mac, found, *_: found):
            self.assertEqual(environment_views.diagnostic(request, "worker"), provider)
        waiter = {"lane": "ui", "environment": {"provider": provider, "profile": "books"},
                  "environmentJob": {"repository": "reader", "round": "r1", "lane": "ui"}}
        found = environment_views.gate([{"role": "worker", "waiters": [waiter]}],
                                       {"environment": str(request), "lane": "ui"}, "reader", "r1")
        self.assertEqual(found["reason"], "Awaiting admission")
        # remote.py
        survey = reading(HERE, kind)
        for item in survey["environments"]["registrations"]:
            item["provider"], item["profile"] = provider, "books"
            item["contract"] = dict(item["contract"], gui=False)   # a user pool may not offer GUI work
        item, _ = remote.environment_candidate(survey, "here", request._asdict())
        self.assertEqual(item and item["provider"], provider)
        # environment_doctor.py
        with patch.object(remote, "isolated_placement", return_value=remote.EnvironmentPlacement([], [], [])), \
                patch.object(execution, "local_provider_health"):
            row, = environment_doctor.inspect_lanes({"lanes": lane(kind), "queue": {"lanes": ["run"]},
                                                     "schemaVersion": 1})
        self.assertEqual(row["provider"], provider)
        # isolation_receipts.py
        record = {"version": 1, "dispatch": "a" * 32, "attempt": "b" * 32, "parentId": "PARENT", "provider": provider,
                  "profile": "books", "profileRevision": 1, "requested": str(request), "actual": str(request),
                  "contract": survey["environments"]["registrations"][0]["contract"], "state": "released",
                  "cleanup": "confirmed", "exitStatus": 0, "outcome": "passed",
                  "workload": {"lane": "run", "project": "c" * 40, "toolkit": "d" * 40}}
        self.assertTrue(isolation_receipts.verified(record, "run", request, "c" * 40))
        other = next(value for value in ("tart", "users") if value != provider)
        self.assertFalse(isolation_receipts.verified({**record, "provider": other}, "run", request, "c" * 40))

    def test_an_unknown_kind_keeps_each_readers_answer(self):
        self.assertIsNone(recovery.isolated_doctor({"requested": "clean-room:books", "physicalHost": "worker"}))
        self.assertIsNone(environment_views.requirement("clean-room:books"))
        with self.assertRaises(isolation.Invalid):
            remote.environment_candidate({}, "here", {"kind": "clean-room", "profile": "books"})
        # A gate that names no known kind still finds a VM waiter.
        waiter = {"lane": "ui", "environment": {"provider": "tart", "profile": "books"},
                  "environmentJob": {"repository": "reader", "round": "r1", "lane": "ui"}}
        found = environment_views.gate([{"role": "worker", "waiters": [waiter]}], {"lane": "ui"}, "reader", "r1")
        self.assertEqual((found["kind"], found["reason"]), ("clean-vm", "Awaiting admission"))


if __name__ == "__main__":
    unittest.main()
