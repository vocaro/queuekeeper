"""Policy and evidence for the pinned guest login runner. No local desktop API or fallback.

The runner owns a continuous, exclusive guard in the guest's console session. Each
operation checks the same lease and process *before* acting. The supervisor also
checks independent replies before authorizing the next operation. Only the Tart
adapter supplies the transport, including during disposable baseline qualification.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import time
import uuid
import zipfile

from queuekeeper import isolated_wire as wire, offload_host as host, waiting
from . import desktop_service

GRANTS = {'automation': 'Automation', 'accessibility': 'Accessibility', 'screen-capture': 'Screen Recording'}
MODES = ('ui', 'books', 'picker')
ANSWER_LIMIT, RESTORE_LIMIT = 300, 120  # the most seconds one answer may take, however busy the Mac is
PHRASE = 'The silver moon rises over the quiet lake'
SERVICE_UNAVAILABLE = b'guest desktop: protected console service unavailable; run desktop-diagnostics'


def protocol(recipe):
    policy = recipe['desktop']
    if (not isinstance(policy, dict) or set(policy) != {'mode', 'bundle', 'uid', 'width', 'height', 'comparison'}
            or policy['mode'] not in MODES or not host.environment_label(policy['bundle'])
            or not host.environment_label(policy['comparison'])
            or any(type(policy[key]) is not int or policy[key] < minimum for key, minimum in
                   [('uid', 501), ('width', 640), ('height', 480)])
            or not recipe['contract']['gui'] or recipe['contract']['network'] != 'none'
            or (policy['mode'] == 'books') != (policy['bundle'] == 'com.apple.iBooks')):
        raise ValueError('guest desktop needs an approved disconnected GUI profile and physical comparison')
    picker = policy['mode'] == 'picker'
    if (recipe['accountState'] != ('pre-consent' if picker else 'signed-out')
            or set(recipe['guiGrants']) != (set() if picker else set(GRANTS))):
        raise ValueError('separate pre-consent picker and authorized guest desktop baselines are required')
    return 'desktop-v1-' + policy['mode']


def fixture(identifier):
    """A single, per-lease EPUB 3 publication. No file on the parent is an input."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip')
        archive.writestr('META-INF/container.xml', '''<container version="1.0"
 xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>
 <rootfile full-path="book.opf" media-type="application/oebps-package+xml"/>
 </rootfiles></container>''')
        archive.writestr('book.opf', f'''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
 <dc:identifier id="id">urn:uuid:{identifier}</dc:identifier><dc:title>Moon {identifier}</dc:title>
 <dc:language>en</dc:language><meta property="dcterms:modified">2026-01-01T00:00:00Z</meta></metadata>
 <manifest><item id="page" href="page.xhtml" media-type="application/xhtml+xml" properties="nav"/></manifest>
 <spine><itemref idref="page"/></spine></package>''')
        archive.writestr('page.xhtml', f'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
 <head><title>Moon</title></head><body><p id="moon">{PHRASE}</p>
 <nav epub:type="toc" hidden="hidden"><ol><li><a href="#moon">Moon</a></li></ol></nav></body></html>''')
    return data.getvalue()


def require(value, **expected):
    # JSON distinguishes false, zero and null. Never accept an unknown state as a safe one.
    if not isinstance(value, dict) or any(key not in value or json.dumps(value[key], sort_keys=True)
                                          != json.dumps(want, sort_keys=True) for key, want in expected.items()):
        raise ValueError('guest desktop did not confirm ' + ', '.join(expected))


def positive(value):
    if type(value) is not int or value <= 0: raise ValueError('missing guest process, window or frame identity')
    return value


class PermissionPrompt(ValueError):
    """Only these fixed operator actions can leave the private guest control channel."""
    def __init__(self, permission, picker):
        action = ('rebuild the separate pre-consent fixture without granting access' if picker else
                  'review ' + GRANTS.get(permission, 'Privacy & Security') +
                  ' for the pinned runner and target in the dedicated guest login')
        super().__init__('Guest permission prompt. Have the operator ' + action +
                         ', then qualify a new stopped baseline. Leave the parent unchanged.')


class Desktop:
    def __init__(self, recipe, attempt, guest, deadline, *, lease=None):
        self.recipe, self.policy = recipe, recipe['desktop']
        self.mode = self.policy['mode']
        self.guest, self.deadline = guest, deadline
        self.binding = {'protocol': protocol(recipe), 'attempt': attempt, 'lease': lease or os.urandom(16).hex()}
        self.last_frame = 0
        self.original_voice = None
        self.restored = False

    def request(self, operation, **fields):
        return {**self.binding, 'operation': operation, 'challenge': os.urandom(16).hex(), **fields}

    def call(self, operation, **fields):
        request = self.request(operation, **fields)
        restoring = operation == 'restore'
        # A busy Mac slows its VMs. Restoring may outlast the deadline, so it has a limit of its own.
        timeout = (min(waiting.stretched(15), RESTORE_LIMIT) if restoring
                   else min(waiting.stretched(30), ANSWER_LIMIT, self.deadline - time.monotonic()))
        if timeout <= 0: raise TimeoutError('guest desktop operation timed out')
        reply = exchange(self.guest, self.recipe, request, timeout, restoring)
        require(reply, **self.binding, operation=operation, challenge=request['challenge'])
        if reply.get('prompt') is not None:
            raise PermissionPrompt(reply['prompt'], self.mode == 'picker')
        if restoring: return reply
        require(reply, held=True, exclusive=True, active=True, unlocked=True, awake=True, virtual=True,
                displayAssertion=True, guarded=True, notificationsAbsent=True, uninterrupted=True,
                uid=self.policy['uid'], consoleUid=self.policy['uid'], dedicated=True, standard=True,
                width=self.policy['width'], height=self.policy['height'], runnerSha256=self.recipe['runnerSha256'],
                runnerPath=self.recipe['runnerPath'], context='console', grants=self.recipe['guiGrants'])
        frame = positive(reply.get('frame'))
        if frame <= self.last_frame: raise ValueError('guest display frames stalled')
        self.last_frame = frame
        if operation == 'reserve': return reply
        target = self.binding['target']
        require(reply, frontmostPid=target['pid'], windowPid=target['pid'], visible=True,
                responsibleBundle=self.policy['bundle'], responsiblePid=target['pid'], launch='console')
        if self.mode == 'picker':
            require(reply, documentsConsent='undetermined', syntheticHome=True)
        else:
            require(reply, automationPid=target['pid'], axPid=target['pid'], capturePid=self.binding['runnerPid'],
                    captureWindow=target['window'], captureSource='on-screen', captureFrame=frame)
            # Require a raw 16 by 16 RGB sample of the visible test pattern/content, not a permission bit.
            tile = wire.bytes_in(reply['rgb'])
            if len(tile) != 16 * 16 * 3 or tile == tile[:3] * 256:
                raise ValueError('blank or missing guest window capture')
        return reply

    def reserve(self):
        fields = {"policy": self.policy}
        if self.recipe.get("desktopService"):
            fields["duration"] = self.deadline - time.monotonic()
        reply = self.call('reserve', **fields)
        if type(reply.get('voiceOver')) is not bool or not host.environment_label(reply.get('session')):
            raise ValueError('unknown guest session or initial VoiceOver state')
        self.original_voice = reply['voiceOver']
        target = reply['target']
        require(target, bundle=self.policy['bundle'], owned=True, uid=self.policy['uid'])
        for key in ('pid', 'start', 'window'): positive(target[key])
        runner = positive(reply.get('runnerPid'))
        if runner == target['pid']: raise ValueError('guest runner and target must be distinct processes')
        self.binding.update(session=reply['session'], runnerPid=runner,
                            target={key: target[key] for key in ('bundle', 'owned', 'uid', 'pid', 'start', 'window')})
        self.call('inspect')

    def exercise(self):
        if self.mode == 'ui': return
        identifier = str(uuid.uuid4())
        contents = fixture(identifier)
        book = {'name': identifier + '.epub', 'sha256': hashlib.sha256(contents).hexdigest(), 'id': identifier}
        self.binding['fixture'] = book
        staged = self.call('stage', data=wire.bytes_out(contents))
        require(staged, scratch=book, regular=True, private=True, links=1)
        if self.mode == 'books':
            empty = {'source': 'Books', 'signedIn': False, 'iCloudSync': False, 'items': []}
            require(self.call('library'), library=empty)
            imported = self.call('import', only=book, ifLibrary=empty)
            require(imported, imported=[book], library={**empty, 'items': [identifier]})
            read = self.call('read', only=book)
            require(read, voiceOver=True, visibleBook=identifier, speechSource='VoiceOver-published',
                    speechPid=self.binding['target']['pid'], speechWindow=self.binding['target']['window'],
                    speechBook=identifier, phrase=PHRASE, banner=False)
        else:
            require(self.call('open-documents'), directory='synthetic-documents', selected=[], imports=[])
            require(self.call('cancel'), canceled=True, imports=[])
            require(self.call('open-scratch'), directory='private-scratch', candidates=[book], imports=[])
            require(self.call('select', only=book), selected=[book], imports=[book])

    def work(self, script):
        self.call('before-work')
        return {'desktop': self.request('work'), 'bootstrap': script}

    def finished(self, request, status):
        require(self.call('after-work'), workloadChallenge=request['desktop']['challenge'],
                loginSession=self.binding['session'], quiescent=True, exitCode=status)

    def probe_launcher(self):
        # Exercise the same guarded login launcher before offering it to a project.
        script = """import json, os, sys
request = json.load(sys.stdin)
print(json.dumps(dict(challenge=request['challenge'], attempt=request['attempt'], uid=os.getuid())))
"""
        request = dict(self.work(script), challenge=os.urandom(16).hex(), attempt=self.binding['attempt'],
                       timeout=waiting.stretched(10))
        timeout = min(request['timeout'], self.deadline - time.monotonic())
        if timeout <= 0: raise TimeoutError('guest console launcher timed out')
        result = self.guest([self.recipe['runnerPath'], 'desktop-work-v1'], data=wire.pack(signed_request(self.recipe, request)),
                            timeout=timeout, interactive=True, restoring=False)
        if result.returncode: raise ValueError('guest console launcher failed')
        # A second line is the service's refusal of what the launch left behind.
        reply, *refusals = [signed_reply(self.recipe, json.loads(line)) for line in result.stdout.splitlines()]
        if refusals: raise ValueError('guest console launcher gave more than one answer')
        require(reply, challenge=request['challenge'], attempt=request['attempt'], uid=self.policy['uid'])
        self.finished(request, 0)

    def restore(self):
        # The service journals the original state and exact fixture before mutation. This operation
        # is idempotent, including after a lost response or a supervisor restart.
        reply = self.call('restore')
        if 'fixture' in self.binding:
            require(reply, fixtureAbsent=True)
            if self.mode == 'books':
                require(reply, library={'source': 'Books', 'signedIn': False, 'iCloudSync': False, 'items': []})
        require(reply, quiescent=True, voiceRestored=True,
                focusRestored=True, assertionReleased=True, released=True, remaining=[], unrelatedChanges=False)
        if self.original_voice is not None: require(reply, voiceOver=self.original_voice)
        self.restored = True

    @contextlib.contextmanager
    def guarded(self):
        try:
            self.reserve()
            self.exercise()
            yield self
        except BaseException:
            # Preserve the original refusal while attempting recovery. A
            # failed restore still leaves restored false for clone disposal.
            with contextlib.suppress(Exception):
                self.restore()
            raise
        else:
            self.restore()


def signed_request(recipe, request):
    service = recipe.get("desktopService")
    return desktop_service.seal(service["key"], request) if service else request


class WorkNotQuiescent(ValueError):
    """The authenticated service refused cleanup after work."""


def signed_reply(recipe, reply, operation="work"):
    service = recipe.get("desktopService")
    if not service: return reply
    try:
        reply = desktop_service.unseal(service["key"], reply)
    except (TypeError, ValueError):
        raise ValueError("guest desktop reply was not authenticated") from None
    if reply.get("error") is not None:
        reasons = {"native-notifications": "macOS is showing a notification or a question in the guest",
                   "login-identity-changed": "dedicated login differs from the protected broker checkpoint",
                   "native-consent": "Documents consent could not be independently verified",
                   "native-library": "Books account, sync and library state could not be verified",
                   "native-speech": "fresh published VoiceOver speech could not be verified",
                   "native-capture": "visible-window capture could not be verified",
                   "native-console": "dedicated active unlocked console could not be verified",
                   "native-guard": "continuous native guard is unavailable",
                   "lease-expired-or-interrupted": "the guard ended the session, as it does when another app comes to the "
                                                   "front, VoiceOver is turned on or off, or the time runs out",
                   "work-not-quiescent": "a process the test started was still running when it ended",
                   "unrestored-quiescent": "a process the test started could not be shown to have ended",
                   "unrestored-voiceRestored": "VoiceOver could not be put back as it was",
                   "unrestored-fixtureAbsent": "the test's own file could not be shown to be gone",
                   "unrestored-focusRestored": "the test app could not be brought back to the front",
                   "unrestored-assertionReleased": "the hold that keeps the guest's screen on could not be released",
                   "permission-automation": "review Automation approval for the pinned guest runner",
                   "permission-accessibility": "review Accessibility approval for the pinned guest runner",
                   "permission-screen-capture": "review Screen Recording approval for the pinned guest runner"}
        # The service answers with fixed words of its own, so one without a sentence here can be shown as it is.
        code = str(reply["error"])
        if len(code) > 60 or not re.fullmatch(r"[a-z]+(-[a-z]+)*", code): code = "unknown reason"
        left = reply.get("left")
        named = ([re.sub(r"[^A-Za-z0-9 ._()?-]", "?", name)[:60] for name in left[:3] if isinstance(name, str)]
                 if isinstance(left, list) else [])
        refusal = WorkNotQuiescent if code == "work-not-quiescent" and operation == "work" else ValueError
        raise refusal(f"guest desktop service refused the operation {operation}: " + reasons.get(code, code) +
                         (": " + ", ".join(named) if named else ""))
    return reply


def exchange(guest, recipe, request, timeout, restoring):
    """Call only the pinned guest endpoint. Never interpret its output as commands or paths."""
    result = guest([recipe['runnerPath'], 'desktop-v1'], data=wire.pack(signed_request(recipe, request)), timeout=timeout,
                   interactive=True, restoring=restoring)
    if result.returncode and result.stderr.strip() == SERVICE_UNAVAILABLE:
        raise ValueError(SERVICE_UNAVAILABLE.decode())
    if result.returncode or len(result.stdout) > 65536:
        raise ValueError('guest desktop runner unavailable')
    return signed_reply(recipe, json.loads(result.stdout), request['operation'])
