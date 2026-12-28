"""Guest desktop policy with a synthetic login runner only."""
import json
import subprocess
import time
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import environment_doctor, isolated_execution as execution, isolated_wire as wire, isolation, remote
from queuekeeper_mac_desktop import desktop_service, guest_desktop as gui, tart_attempt
from test_support.environments import HERE, PEER, lane, reading
from test_support.guest_desktop import Login, profile


class GuestDesktop(unittest.TestCase):
    def test_authorized_run_and_separate_pre_consent_cases(self):
        books, picker, app = Login(), Login('picker'), Login('ui')
        for guest in (books, picker, app): guest.run()
        self.assertEqual(books.calls, ['reserve', 'inspect', 'stage', 'library', 'import', 'read', 'work', 'restore'])
        self.assertEqual(picker.calls, ['reserve', 'inspect', 'stage', 'open-documents', 'cancel',
                                        'open-scratch', 'select', 'work', 'restore'])
        self.assertNotEqual(books.book['id'], picker.book['id'])
        self.assertEqual(app.calls, ['reserve', 'inspect', 'work', 'restore'])

    def test_a_refusal_after_the_launch_answered_says_why(self):
        key = "ab" * 32
        for refusal, wanted in ((desktop_service.seal(key, {"error": "work-not-quiescent"}), "still running when it ended$"),
                                (desktop_service.seal(key, {"error": "work-not-quiescent", "left": ["yes", "a/b", 3]}),
                                 "still running when it ended: yes, a\\?b$"),
                                (desktop_service.seal(key, {"error": "work-unconfirmed"}), "operation work: work-unconfirmed$"),
                                (desktop_service.seal(key, {"error": "/Users/qk-test/a file"}), "unknown reason$"),
                                (desktop_service.seal(key, {"exitCode": 0}), "more than one answer")):
            guest = Login("ui")
            session = gui.Desktop(guest.recipe, "guest-only", guest.endpoint, time.monotonic() + host_isolation.stretched(60))
            def answered(args, **options):
                request = json.loads(options["data"])
                first = desktop_service.seal(key, dict(challenge=request["challenge"], attempt=request["attempt"], uid=501))
                return subprocess.CompletedProcess(args, 0, wire.pack(first) + b"\n" + wire.pack(refusal) + b"\n", b"")
            with self.subTest(wanted=wanted), patch.object(session, "work", return_value={}), \
                    patch.object(session, "guest", side_effect=answered), patch.object(gui, "signed_request", lambda _, value: value), \
                    patch.dict(guest.recipe, desktopService={"key": key}), self.assertRaisesRegex(ValueError, wanted):
                session.probe_launcher()

    def test_unsafe_library_never_receives_input(self):
        empty = dict(source='Books', signedIn=False, iCloudSync=False, items=[])
        for change in (dict(signedIn=True), dict(signedIn=None), dict(iCloudSync=True), dict(iCloudSync=0),
                       dict(items=['other']), dict(source='file-system')):
            guest = Login(fault='library', library={**empty, **change})
            with self.subTest(change=change), self.assertRaises(ValueError): guest.run()
            self.assertNotIn('import', guest.calls)
            self.assertEqual(guest.calls[-1], 'restore')

    def test_login_focus_display_consent_and_capture_must_all_match(self):
        for change in (dict(unlocked=False), dict(awake=False), dict(active=False), dict(standard=False),
                       dict(uid=502), dict(consoleUid=502), dict(virtual=False), dict(width=800),
                       dict(frame=1), dict(displayAssertion=False), dict(held=False), dict(lease='stale'),
                       dict(notificationsAbsent=False), dict(session='parent'), dict(guarded=False),
                       dict(frontmostPid=78), dict(windowPid=78), dict(automationPid=None), dict(axPid=80),
                       dict(runnerSha256='b' * 64), dict(capturePid=13), dict(grants=[]), dict(captureFrame=1),
                       dict(captureSource='offscreen'), dict(rgb=wire.bytes_out(bytes(768))), dict(challenge='replay')):
            guest = Login(fault='inspect', **change)
            with self.subTest(change=change), self.assertRaises(ValueError): guest.run()
            self.assertEqual(guest.calls, ['reserve', 'inspect', 'restore'])

    def test_speech_and_restoration_are_required(self):
        for key, value in [('phrase', ''), ('speechSource', 'synthesized'), ('speechWindow', 10),
                           ('banner', True), ('visibleBook', 'other'), ('voiceOver', False)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                Login(fault='read', **{key: value}).run()
        for change in (dict(voiceOver=True), dict(voiceRestored=False), dict(released=False),
                       dict(remaining=['fixture']), dict(fixtureAbsent=False), dict(unrelatedChanges=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Login(fault='restore', **change).run()

    def test_wrong_picker_identity_or_selection_stops_the_sequence(self):
        for op, change in [('inspect', dict(responsiblePid=10)), ('inspect', dict(responsibleBundle='other')),
                           ('inspect', dict(launch='ssh')), ('inspect', dict(documentsConsent='granted')),
                           ('open-documents', dict(directory='personal')), ('cancel', dict(imports=['wrong'])),
                           ('open-scratch', dict(candidates=['wrong'])), ('stage', dict(links=2)),
                           ('select', dict(imports=['wrong', 'extra']))]:
            guest = Login('picker', op, **change)
            with self.subTest(op=op, change=change), self.assertRaises(ValueError): guest.run()
            self.assertEqual(guest.calls[-2:], [op, 'restore'])

    def test_prompts_are_actionable_and_never_grant_access(self):
        for mode, words in [('books', 'Screen Recording'), ('picker', 'without granting access')]:
            guest = Login(mode, 'inspect', prompt='screen-capture')
            with self.assertRaisesRegex(gui.PermissionPrompt, words): guest.run()
            self.assertEqual(guest.calls, ['reserve', 'inspect', 'restore'])

    def test_missing_service_diagnostic_is_fixed_and_private(self):
        recipe = profile("books")
        request = {"operation": "reserve"}
        for error, expected in ((gui.SERVICE_UNAVAILABLE, "protected console service unavailable"),
                                (b"private fixture data", "guest desktop runner unavailable")):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, expected):
                gui.exchange(lambda *args, **kwargs: subprocess.CompletedProcess(args, 2, b"", error),
                             recipe, request, 10, False)

    def test_profiles_cannot_substitute_for_each_other(self):
        for mode, change in [('books', dict(guiGrants=[])), ('picker', dict(accountState='signed-out')),
                             ('ui', dict(contract=dict(gui=True, network='outbound'))),
                             ('picker', dict(guiGrants=['automation']))]:
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                gui.protocol({**profile(mode), **change})

    def test_only_the_guarded_guest_consumes_the_desktop_flags(self):
        flags = dict(foreground=True, display=True, unlockedScreen=True)
        project = {'lanes': lane(**flags)}
        self.assertEqual(execution.guest_config('parent', project)['lanes'], lane(**flags))
        with patch.object(execution, '_guest_lane', ('guest', 'run', None, True)):
            self.assertEqual(execution.guest_config('parent', project)['lanes'], lane(**flags))
            self.assertEqual(execution.guest_config('guest', project)['lanes'], {'run': {'command': ['test']}})

    def test_pre_consent_doctor_cannot_certify_an_authorized_profile(self):
        record = dict(contract={'gui': True}, identity='guest', marker='runner')
        measured = dict(identity='guest', runnerIdentity='runner', contract=record['contract'], toolVersion='1.0',
                        standardUser=True, noHostShares=True, networkEnforced=True, privacyVerified=True,
                        desktopVerified=True, pickerVerified=True, captureVerified=False)
        self.assertEqual(environment_doctor.probe_facts(record, measured, picker=True), '1.0')
        with self.assertRaises(environment_doctor.ProbeRefusal):
            environment_doctor.probe_facts(record, measured)
        with self.assertRaises(environment_doctor.ProbeRefusal):
            environment_doctor.probe_facts(record, dict(measured, pickerVerified=False), picker=True)

    def test_unqualified_cli_and_older_receivers_refuse_before_packaging(self):
        lanes = lane(foreground=True, display=True, unlockedScreen=True)
        backend = object.__new__(tart_attempt.TartAttempts)
        for mac in (HERE, PEER):
            item = reading(mac)['environments']['registrations'][0]
            placement = remote.EnvironmentPlacement([(1, 0, mac, item)], [], [])
            with patch.object(remote, 'isolated_placement', return_value=placement), \
                    patch.object(execution, 'provider_for', return_value=backend), \
                    patch.object(execution, 'package', side_effect=AssertionError('packaged unsupported desktop')):
                for protocol in (None, 'older'):
                    item['desktopProtocol'] = protocol
                    with self.assertRaises(isolation.Unavailable):
                        execution.execute(None, {'lanes': lanes}, type('Args', (), {})(),
                                          {'run': isolation.Requirement('clean-vm', 'books-ui-v1')}, {}, None)
                item['desktopProtocol'] = 'desktop-v1-books'
                self.assertTrue(execution.placements(lanes, 'run', 'tart', {})[1].ready)
                self.assertFalse(execution.placements(lane(), 'run', 'tart', {})[1].ready)
