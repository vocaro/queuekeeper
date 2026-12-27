"""All console sessions, captures, speech, books and picker operations are in memory."""
import hashlib
import io
import json
import subprocess
import time
import zipfile

import host_isolation
from queuekeeper import isolated_wire as wire
from queuekeeper_mac_desktop import guest_desktop as gui

USES = ("queuekeeper_mac_desktop",)


def profile(mode):
    return dict(contract=dict(gui=True, network='none'), runnerPath='/qk-guest', runnerSha256='a' * 64,
                desktop=dict(mode=mode, bundle='com.apple.iBooks' if mode == 'books' else 'test.Picker',
                             uid=501, width=1440, height=900, comparison='pilot-1'),
                guiGrants=[] if mode == 'picker' else list(gui.GRANTS),
                accountState='pre-consent' if mode == 'picker' else 'signed-out')


class Login:
    def __init__(self, mode='books', fault=None, **changes):
        self.recipe = profile(mode)
        self.calls = []
        self.fault, self.changes = fault, changes
        self.work = None

    def send(self, request, timeout, restoring):
        operation = request['operation']
        assert restoring == (operation == 'restore')
        assert 0 < timeout <= (gui.RESTORE_LIMIT if restoring else gui.ANSWER_LIMIT)
        self.calls.append(operation)
        bundle = self.recipe['desktop']['bundle']
        frame = len(self.calls)
        reply = {key: request[key] for key in ('protocol', 'lease', 'attempt', 'challenge', 'operation')}
        if 'fixture' in request: reply['fixture'] = request['fixture']
        reply.update(held=True, exclusive=True, active=True, unlocked=True, awake=True, virtual=True,
                     displayAssertion=True, guarded=True, notificationsAbsent=True, uninterrupted=True,
                     uid=501, consoleUid=501, dedicated=True, standard=True, width=1440, height=900,
                     runnerSha256='a' * 64, runnerPath='/qk-guest', context='console', grants=self.recipe['guiGrants'],
                     session='guest-login', frame=frame, voiceOver=False, runnerPid=12,
                     target=dict(bundle=bundle, owned=True, uid=501, pid=77, start=5, window=9),
                     frontmostPid=77, windowPid=77, visible=True, responsibleBundle=bundle,
                     responsiblePid=77, launch='console')
        if self.recipe['desktop']['mode'] == 'picker':
            reply.update(documentsConsent='undetermined', syntheticHome=True)
        else:
            reply.update(automationPid=77, axPid=77, capturePid=12, captureWindow=9,
                         captureSource='on-screen', captureFrame=frame, rgb=wire.bytes_out(bytes(range(256)) * 3))
        if operation == 'stage':
            content = wire.bytes_in(request['data'])
            self.book = request['fixture']
            assert self.book['sha256'] == hashlib.sha256(content).hexdigest()
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                assert self.book['id'] in archive.read('book.opf').decode()
                assert gui.PHRASE in archive.read('page.xhtml').decode()
            reply.update(scratch=self.book, regular=True, private=True, links=1)
        if operation == 'library':
            reply.update(library=dict(source='Books', signedIn=False, iCloudSync=False, items=[]))
        if operation == 'import':
            assert request['only'] == self.book
            reply.update(imported=[self.book], library={**request['ifLibrary'], 'items': [self.book['id']]})
        if operation == 'read':
            reply.update(voiceOver=True, visibleBook=self.book['id'], speechSource='VoiceOver-published',
                         speechPid=77, speechWindow=9, speechBook=self.book['id'], phrase=gui.PHRASE, banner=False)
        if operation == 'open-documents': reply.update(directory='synthetic-documents', selected=[], imports=[])
        if operation == 'cancel': reply.update(canceled=True, imports=[])
        if operation == 'open-scratch': reply.update(directory='private-scratch', candidates=[self.book], imports=[])
        if operation == 'select':
            assert request['only'] == self.book
            reply.update(selected=[self.book], imports=[self.book])
        if operation == 'after-work':
            reply.update(workloadChallenge=self.work['challenge'], loginSession='guest-login', quiescent=True, exitCode=0)
        if restoring:
            reply.update(fixtureAbsent=True, library=dict(source='Books', signedIn=False, iCloudSync=False, items=[]),
                         quiescent=True, voiceRestored=True, focusRestored=True,
                         assertionReleased=True, released=True, remaining=[], unrelatedChanges=False)
        if self.fault == operation: reply.update(self.changes)
        return reply

    def run(self):
        deadline = time.monotonic() + host_isolation.stretched(60)
        with gui.Desktop(self.recipe, 'guest-only', self.endpoint, deadline).guarded():
            self.calls.append('work')

    def endpoint(self, args, **options):
        assert options['interactive']
        request = json.loads(options['data'])
        if args == ['/qk-guest', 'desktop-work-v1']:
            self.work = request['desktop']
            assert self.calls[-1] == 'before-work' and 'os.getuid()' in request['bootstrap']
            self.calls.append('probe-launcher')
            reply = dict(challenge=request['challenge'], attempt=request['attempt'], uid=501)
            return subprocess.CompletedProcess(args, 0, wire.pack(reply), b'')
        assert args == ['/qk-guest', 'desktop-v1']
        answer = self.send(request, options['timeout'], request['operation'] == 'restore')
        return subprocess.CompletedProcess(args, 0, wire.pack(answer), b'')
