"""Verify the limits of offline setup and local identity evidence without a guest."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import uuid

import host_isolation
from queuekeeper_mac_desktop import desktop_service as broker, tart_bootstrap, tart_desktop_service, tart_provisioning, tart_runner
from test_support.guest_desktop import profile


class FirstUse(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="qk-586-first-use-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "qk-test"
        self.home.mkdir(mode=0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.journal = broker.Journal(self.state)
        self.guid = str(uuid.uuid4())
        self.uid = os.getuid()

    def identity(self):
        # Inject a synthetic local Directory Services record. Only metadata of
        # the private test directory is read; never query an actual account.
        return broker.local_login_identity(self.uid, home=self.home, read=lambda:
            f"GeneratedUID: {self.guid}\nUniqueID: {self.uid}\nNFSHomeDirectory: {self.home}\n")

    def test_checkpoint_distinguishes_account_and_home_replacement_but_not_copied_state(self):
        first = self.identity()
        self.assertRegex(first, r"^[0-9a-f]{64}$")
        checkpoint = broker.LoginCheckpoint(self.journal, self.identity)
        self.assertEqual(checkpoint.status(), "matched")
        (self.home / "synthetic-copied-app-state").write_text("previously used")
        self.assertEqual(checkpoint.status(), "matched")
        self.guid = str(uuid.uuid4())
        self.assertEqual(checkpoint.status(), "changed")  # same UID/name/home, different account record
        self.guid = str(uuid.uuid4())
        self.home.rename(self.root / "old-home")
        self.home.mkdir(mode=0o700)
        self.assertNotEqual(self.identity(), first)
        # A genuinely new private directory and new GUID can still receive
        # old application data before the protected checkpoint is created.
        (self.home / "synthetic-copied-app-state").write_text("previously used")
        self.assertEqual(checkpoint.status(), "changed")
        self.assertEqual(broker.LoginCheckpoint(self.journal, self.identity).status(), "changed")
        self.home.chmod(0o777)
        self.assertEqual(checkpoint.status(), "unknown")
        self.home.chmod(0o700)
        self.home.rename(self.root / "replacement")
        self.home.symlink_to(self.root / "replacement", target_is_directory=True)
        self.assertIsNone(self.identity())
        self.assertIsNone(broker.local_login_identity(self.uid, home=self.home, read=lambda: "unknown"))

    def test_unknown_or_missing_checkpoint_cannot_be_reconstructed_after_use(self):
        checkpoint = broker.LoginCheckpoint(self.journal, lambda: None)
        self.assertEqual(checkpoint.status(), "unknown")
        self.assertEqual(broker.LoginCheckpoint(self.journal, self.identity).status(), "unknown")
        checkpoint.marker.path.unlink()
        self.journal.save({"phase": "restored"})
        self.assertEqual(broker.LoginCheckpoint(self.journal, self.identity).status(), "unknown")

    def test_offline_history_does_not_distinguish_application_state_for_either_profile(self):
        for mode in ("books", "picker"):
            with self.subTest(mode=mode):
                recipe = profile(mode)
                recipe.update(ipsw={"path": "/synthetic.ipsw", "sha256": "a" * 64}, osBuild="24E248",
                              runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH)
                recipe["contract"].update(os="macos-15.4", mode="fresh-provisioning")
                plan = {"parentId": "synthetic-parent", "provisioningPolicy": tart_provisioning.policy(recipe),
                        "installation": {"version": "synthetic"}}
                recipe["desktopService"] = {"key": "a" * 64, "payloadSha256": "b" * 64,
                                            "installerSha256": "b" * 64, "serviceSha256": "d" * 64,
                                            "bootstrapSha256": "e" * 64, "pythonSha256": "f" * 64, "agentSha256": "b" * 64}
                plan["provisioningPolicy"] = tart_provisioning.policy(recipe)
                materials = tart_bootstrap.public({name: {"sha256": "b" * 64, "size": 1} for name in tart_bootstrap.ALL_FILES})
                observations = {"runnerVersion": tart_runner.RUNNER_VERSION, "diagnosticProtocol": 1,
                                "testIdentity": "confirmed", "visibleFileKeysEmpty": "unknown", "primaryConsole": "test-user-present",
                                "localMounts": "confirmed", "noRoutableAddresses": "confirmed", "transportParent": "confirmed",
                                "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                                "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"}
                origin = {"image": {**recipe["ipsw"], "build": "24E248", "os": "15.4"}, "bootstrapArtifacts": materials,
                          "freshProvisioning": tart_provisioning.restored(plan, "c" * 64)}
                # Two valid fingerprints of two different attended results.
                # One history includes an import or prior picker launch; the
                # other does not. Neither includes a measured app-state event.
                proofs = []
                for prior_use in (False, True):
                    # Synthetic disk contents stand for app-owned state, not
                    # an Apple database layout. The host measures bytes only.
                    app_state = ({"items": ["earlier-synthetic-book"] if prior_use else [], "syncEnabled": prior_use}
                                 if mode == "books" else {"previousLaunch": prior_use,
                                                         "documentsConsent": "allowed" if prior_use else "undetermined"})
                    disk = self.root / f"{mode}-{prior_use}.synthetic"
                    disk.write_bytes(broker.canonical({"appState": app_state, "staged": False}))
                    after = hashlib.sha256(disk.read_bytes()).hexdigest()
                    disk.write_bytes(broker.canonical({"appState": app_state, "staged": True}))
                    staged = hashlib.sha256(disk.read_bytes()).hexdigest()
                    attended = tart_provisioning.advance(origin, "attended", "c" * 64, after, materials=materials)
                    history = tart_provisioning.advance(attended, "staged", after, staged, observations=observations)
                    proof, _ = tart_provisioning.verify(history, plan["parentId"], recipe, plan["installation"], staged, staged=True)
                    proofs.append(proof)
                    with self.assertRaises(ValueError):
                        tart_provisioning.verify(history, plan["parentId"], recipe, plan["installation"], after, staged=True)
                    with self.assertRaises(ValueError):
                        tart_provisioning.verify(attended, plan["parentId"], recipe, plan["installation"], after, staged=True)
                self.assertNotEqual(*proofs)
                native = Mock()
                native.snapshot.side_effect = broker.Refused("native-library" if mode == "books" else "native-consent")
                service = broker.Service(self.journal, native, recipe["desktop"], {"path": recipe["runnerPath"], "sha256": recipe["runnerSha256"]},
                                         login_checkpoint=broker.LoginCheckpoint(self.journal, self.identity))
                facts = service.starting_conditions()
                self.assertEqual(facts["loginContinuity"], "matched")
                self.assertEqual(facts["applicationHistory"], "unknown")
                self.assertEqual(facts["booksLibrary" if mode == "books" else "documentsConsent"], "unknown")
                self.assertEqual(tart_desktop_service.starting_conditions(mode, facts), facts)
                with self.assertRaisesRegex(broker.Refused, "native-library|native-consent"):
                    service.reserve({"policy": recipe["desktop"], "protocol": "desktop-v1-" + mode, "duration": 10})
                self.assertIsNone(self.journal.load())
                native.reserve.assert_not_called()
                native.stage.assert_not_called()
                original = self.guid
                self.guid = str(uuid.uuid4())
                native.snapshot.reset_mock()
                with self.assertRaisesRegex(broker.Refused, "login-identity-changed"):
                    service.reserve({"policy": recipe["desktop"], "protocol": "desktop-v1-" + mode, "duration": 10})
                native.snapshot.assert_not_called()
                self.guid = original
                with self.assertRaises(ValueError):
                    tart_desktop_service.starting_conditions(mode, {**facts, "applicationHistory": "never-used"})
                with self.assertRaises(ValueError):
                    tart_desktop_service.starting_conditions(mode, {**facts, "brokerLease": "restored"})
