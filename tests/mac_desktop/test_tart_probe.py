"""Qualification and execution hold a strict guest to one probe contract. Both guests here are synthetic."""
import host_isolation  # noqa: F401 -- first, as every test module

import contextlib
import json
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

from queuekeeper import waiting
from queuekeeper_mac_desktop import tart_attempt, tart_baseline, tart_probe
from test_support.environments import CONTRACT

RECIPE = {"contract": CONTRACT, "osBuild": "24E248", "xcodeBuild": "16E140", "xcodePath": "/Xcode.app",
          "runnerPath": "/qk-guest", "runnerSha256": "a" * 64, "runnerVersion": "1.0", "accountState": "pre-consent",
          "guiGrants": []}
AGREEING = {"runnerVersion": "1.0", "runnerProtocol": 1, "accountState": "pre-consent", "guiGrants": [], "gui": False,
            "network": "none", "hostShares": False, "personalAccounts": False, "reusableSigningKeys": False,
            "testIdentity": True}
WRONG = {"runnerVersion": "2.0", "runnerProtocol": 2, "accountState": "signed-out", "guiGrants": ["accessibility"],
         "gui": True, "network": "outbound", "hostShares": True, "personalAccounts": True, "reusableSigningKeys": True,
         "testIdentity": False}
# Values Python's == or a truth test could take for the expected one, and unknown observations.
RETYPED = {"runnerVersion": 1.0, "runnerProtocol": True, "accountState": None, "guiGrants": None, "gui": 0,
           "network": None, "hostShares": 0, "personalAccounts": None, "reusableSigningKeys": "false", "testIdentity": 1}
MISMATCHES = [
    *((f"wrong {key}", dict(AGREEING, **{key: value})) for key, value in WRONG.items()),
    *((f"retyped {key}", dict(AGREEING, **{key: value})) for key, value in RETYPED.items()),
    *((f"missing {key}", {name: value for name, value in AGREEING.items() if name != key}) for key in AGREEING),
    ("unknown field", dict(AGREEING, secret="private fixture output")),
    ("unknown null field", dict(AGREEING, prompt=None)),
    ("not an object", [AGREEING]),
]
BASELINE_REFUSAL = "guest baseline probe did not meet the approved contract"
ATTEMPT_REFUSAL = "Tart guest integrations, network or test identity probe failed"


class Guest:
    """One strict guest's answers, counting the probes it was asked for."""
    def __init__(self, observed):
        self.observed, self.probes = observed, 0

    def __call__(self, *words, **options):
        if words == ("/usr/bin/id", "-u"): return "501"
        if words == ("/usr/bin/id", "-Gn"): return "staff"
        if words[0] == "/usr/bin/sw_vers": return "24E248" if words[1] == "-buildVersion" else "15.4"
        if words[0] == "/usr/bin/shasum": return "a" * 64 + "  /qk-guest"
        if words[0].endswith("/xcodebuild"): return "Xcode 16.3\nBuild version 16E140"
        if words[0] == "/usr/bin/env": return "True"
        if words == ("/qk-guest", "baseline-probe"):
            self.probes += 1
            return json.dumps(self.observed)
        raise AssertionError(f"unexpected guest operation {words}")


def qualify(guest, *, recipe=RECIPE, network="none"):
    provider = Mock()
    provider.running_guest.return_value = contextlib.nullcontext(guest)
    return tart_baseline.Baselines.probe(provider, {"installation": {}, "network": network}, recipe, "qk-probe-fake")


def execute(guest, *, recipe=RECIPE):
    provider = Mock()
    provider.guest.side_effect = lambda attempt, record, args, **options: subprocess.CompletedProcess(
        args, 0, guest(*args).encode(), b"")
    tart_attempt.TartAttempts.verify_guest(provider, {}, {"recipe": recipe},
                                           time.monotonic() + host_isolation.stretched(60))


class Patience(unittest.TestCase):
    def test_a_busy_mac_gives_each_answer_longer_but_never_past_the_deadline(self):
        for factor, left, least, most in ((1, 1000, 60, 60), (30, 3000, 1800, 1800), (30, 50, 40, 50)):
            allowed = []
            provider = Mock()

            def answer(attempt, record, args, *, timeout, **options):
                allowed.append(timeout)
                return subprocess.CompletedProcess(args, 0, Guest(AGREEING)(*args).encode(), b"")
            provider.guest.side_effect = answer
            with (self.subTest(factor=factor, left=left), patch.object(time, "monotonic", return_value=5000.0),
                  patch.object(waiting, "stretch_reading", return_value={"factor": factor})):
                tart_attempt.TartAttempts.verify_guest(provider, {}, {"recipe": RECIPE}, 5000.0 + left)
                self.assertTrue(allowed)
                self.assertTrue(all(least <= seconds <= most for seconds in allowed), allowed)

    def test_a_command_the_guest_does_not_answer_is_named(self):
        provider = Mock()

        def answer(attempt, record, args, **options):
            if args[0].endswith("/xcodebuild"): raise TimeoutError("isolated transport was interrupted or timed out")
            return subprocess.CompletedProcess(args, 0, Guest(AGREEING)(*args).encode(), b"")
        provider.guest.side_effect = answer
        with self.assertRaisesRegex(TimeoutError, "did not answer xcodebuild"):
            tart_attempt.TartAttempts.verify_guest(provider, {}, {"recipe": RECIPE}, time.monotonic() + waiting.stretched(60))


class ProbeContract(unittest.TestCase):
    def test_both_phases_accept_the_agreeing_answer_in_either_key_order(self):
        for observed in (AGREEING, dict(reversed(AGREEING.items()))):
            guest = Guest(observed)
            record = qualify(guest)
            execute(guest)
            self.assertEqual(guest.probes, 2)
            # The record a qualification stores keeps its fields.
            self.assertEqual(record, dict(AGREEING, osBuild="24E248", xcodeBuild="16E140", xcodePath="/Xcode.app",
                                          runnerPath="/qk-guest", runnerSha256="a" * 64))

    def test_both_phases_refuse_each_mismatch_in_their_own_words(self):
        for name, observed in MISMATCHES:
            for phase, refusal in ((qualify, BASELINE_REFUSAL), (execute, ATTEMPT_REFUSAL)):
                with self.subTest(name, phase=phase.__name__):
                    with self.assertRaises(ValueError) as refused:
                        phase(Guest(observed))
                    self.assertEqual(str(refused.exception), refusal)

    def test_a_changed_attempt_is_refused_after_a_passing_baseline(self):
        for key, value in WRONG.items():
            with self.subTest(key):
                guest = Guest(AGREEING)
                qualify(guest)
                guest.observed = dict(AGREEING, **{key: value})
                with self.assertRaisesRegex(ValueError, ATTEMPT_REFUSAL):
                    execute(guest)
                self.assertEqual(guest.probes, 2)

    def test_each_phase_supplies_its_own_network_expectation(self):
        outbound = dict(AGREEING, network="outbound")
        # Qualification requires the reviewed plan's network, an attempt the recorded recipe's contract.
        self.assertEqual(qualify(Guest(outbound), network="outbound")["network"], "outbound")
        with self.assertRaisesRegex(ValueError, ATTEMPT_REFUSAL):
            execute(Guest(outbound))
        execute(Guest(outbound), recipe=dict(RECIPE, contract=dict(CONTRACT, network="outbound")))
        self.assertEqual(tart_probe.expected_fields(RECIPE, network="outbound"), outbound)


if __name__ == "__main__":
    unittest.main()
