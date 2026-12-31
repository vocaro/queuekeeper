"""Disposable Tart lifecycle and authenticated transport, using a fake executable and guest only."""
import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import sys
import signal
import socket
import subprocess
import time
from unittest.mock import patch

import host_isolation
from queuekeeper import environment_attempts, guest_network, isolated_execution as execution, isolated_transport, isolated_wire, isolation, offload_host as host, remote, resources, processes, waiting
from queuekeeper_mac_desktop import guest_desktop, tart_attempt, tart_baseline, tart_guest, tart_host, tart_relay, tart_runner
from test_support import toolkit
from test_support.guest_desktop import Login, profile
from test_support.environments import AdmissionMac, CONTRACT, DEFINITION, VM


FAKE = r'''
import base64, json, os, pathlib, shutil, socket, sys, time
storage = pathlib.Path(os.environ['TART_HOME'])
vms = storage / 'vms'
mode = (storage / 'mode').read_text()
words = sys.argv[1:]
command = words.pop(0)
if command == 'exec' and words[0] == '-i': words.pop(0)
name = words.pop(0)
vm = vms / name
with (storage / 'calls').open('a') as stream: print(command, name, file=stream)
if command == 'list':
    print(json.dumps([{'Source': 'local', 'Name': item.name} for item in vms.iterdir() if item.is_dir()]))
elif command == 'get':
    assert vm.is_dir()
    running = False
    if (vm / 'pid').exists():
        try: os.kill(int((vm / 'pid').read_text()), 0); running = (vm / 'control.sock').exists()
        except ProcessLookupError: pass
    print(json.dumps({'OS': 'darwin', 'State': 'running' if running else 'stopped', 'Running': running, 'Memory': 2048}))
elif command == 'create':
    vm.mkdir()
    for file in ('config.json', 'disk.img', 'nvram.bin'):
        (vm / file).write_text('baseline ' + file)
elif command == 'clone':
    assert 'TART_NO_AUTO_PRUNE' in os.environ
    if mode == 'clone-fail': sys.exit(1)
    shutil.copytree(vm, vms / words[0])
elif command == 'run':
    assert name.startswith('qk-') and '--net-fd' in words and '--no-graphics' in words
    assert all(flag in words for flag in ('--no-clipboard', '--no-audio', '--no-usb-accessories'))
    assert '--dir' not in words and '--net-softnet' not in words
    assert socket.socket(fileno=int(words[words.index('--net-fd') + 1])).family == socket.AF_UNIX
    if mode == 'boot-fail': sys.exit(1)
    if mode == 'boot-timeout': time.sleep(30); sys.exit(1)
    os.chdir(vm)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind('control.sock')
        (vm / 'pid').write_text(str(os.getpid()))
        while not (vm / 'stop').exists(): time.sleep(.02)
        (vm / 'control.sock').unlink()
elif command == 'stop':
    (vm / 'stop').touch()
    while (vm / 'control.sock').exists(): time.sleep(.02)
elif command == 'delete':
    if mode != 'delete-fail': shutil.rmtree(vm)
elif command == 'exec':
    assert (vm / 'control.sock').exists()
    if words[0] == '/bin/sh':
        delivered = vm / 'input'
        if len(words) == 5:
            part = sys.stdin.buffer.read()
            assert 0 < len(part) <= 16 * 1024 * 1024
            if mode == 'input-fail' and delivered.exists(): sys.exit(1)
            with delivered.open('ab') as stream: stream.write(part)
            sys.exit(0)
        words = words[5:]
        sys.stdin = delivered.open()
        delivered.unlink()
    tool = words[0]
    if tool == '/bin/echo': print(words[1])
    elif words == ['/usr/bin/id', '-u']: print('501')
    elif words == ['/usr/bin/id', '-Gn']: print('staff admin' if mode == 'wrong-identity' else 'staff')
    elif tool == '/usr/bin/sw_vers': print('24E248' if words[1] == '-buildVersion' else '15.4')
    elif tool == '/usr/bin/shasum':
        if mode == 'missing-runner': sys.exit(1)
        print('a' * 64 + '  /qk-guest')
    elif tool.endswith('/xcodebuild'): print('Xcode 16.3\nBuild version 16E140')
    elif tool == '/qk-guest':
        print(json.dumps({'runnerVersion': '1.0', 'accountState': 'pre-consent', 'guiGrants': [],
                          'runnerProtocol': 1, 'gui': False, 'network': 'outbound' if mode == 'network-fail' else 'none',
                          'hostShares': False, 'personalAccounts': False, 'reusableSigningKeys': False, 'testIdentity': True}))
    elif tool == '/usr/bin/env' and words[-1].startswith('import sys;'): print('True')
    elif tool == '/usr/bin/env' and {'front', 'carrier', 'check'} & set(words): os.execv(tool, words)
    elif tool == '/usr/bin/env':
        request = json.load(sys.stdin)
        work = request['workload']
        identity = {key: work[key]['commit'] for key in ('project', 'toolkit')}
        identity.update(lane=work['lane'], siblings={s['name']: s['tree']['commit'] for s in work['siblings']},
                        isolation=':'.join(work['requirement'][key] for key in ('kind', 'profile', 'mode', 'systemKeychain') if key in work['requirement']),
                        arguments=work['arguments'], expect=work['expect'])
        if 'network' in work['requirement']: identity['isolation'] += ' network ' + ','.join(work['requirement']['network'])
        assert (vm / 'disk.img').read_text() == 'baseline disk.img'
        assert not (vm / 'user-marker').exists()
        (vm / 'disk.img').write_text('synthetic system marker')
        (vm / 'user-marker').write_text('synthetic user marker')
        print(json.dumps({'challenge': request['challenge'], 'attempt': request['attempt'],
                          'stream': 'stdout', 'data': 'dGVzdCBvdXRwdXQK'}), flush=True)
        network = request.get('network')
        if network:
            secret = base64.b64decode(network['secrets']['KEY'])
            with socket.create_connection(('127.0.0.1', network['port']), timeout=20) as client:
                client.sendall(b'CONNECT evil.example.com:443 HTTP/1.1\r\n\r\n')
                assert b' 403 ' in client.recv(100)
            for part in (secret[:40], secret[40:]):
                print(json.dumps({'challenge': request['challenge'], 'attempt': request['attempt'],
                                  'stream': 'stdout', 'data': base64.b64encode(part).decode()}), flush=True)
        if mode == 'lost-connection': sys.exit(1)
        if mode == 'work-cancel': time.sleep(30); sys.exit(1)
        status = 2 if mode == 'startup-refused' else 1 if mode == 'assertion' else 0
        receipt = {'project': {'revision': identity['project']}, 'toolkit': {'revision': identity['toolkit']},
                   'siblings': {}, 'outcome': 'failed' if status else 'passed', 'tests': {'executed': 1}}
        files = {'source.json': base64.b64encode(json.dumps(receipt).encode()).decode(),
                 'run.log': base64.b64encode(b'test output\n' + (secret if network else b'')).decode()}
        if mode == 'startup-refused': files = {}
        if mode == 'export-fail': files['../escape'] = 'YQ=='
        print(json.dumps({'challenge': 'wrong' if mode == 'wrong-result' else request['challenge'],
                          'attempt': request['attempt'], 'workload': identity, 'exitCode': status,
                          'guestSeconds': {'staging': 0.1, 'workload': 0.2, 'collection': 0.3},
                          'files': files}))
    else: sys.exit(1)
else: sys.exit(1)
'''


class Clones(AdmissionMac):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(toolkit.snapshot())

    def setUp(self):
        super().setUp()
        self.storage = self.base / 'inventory'
        (self.storage / 'vms').mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {'TART_HOME': str(self.storage)}))
        self.backend = tart_attempt.TartAttempts(self.registry, self.base)
        self.enterContext(patch.object(tart_baseline, "apfs_volume", return_value=True))
        self.disk = self.enterContext(patch.object(tart_baseline, "volume_identity", return_value={"uuid": "fixture-volume"}))
        self.template = self.vm(DEFINITION['source'])
        self.unrelated = self.vm('unrelated')
        self.mode('ok')
        self.program = host_isolation.executable(self.base / 'fake-tart', '#!' + sys.executable + '\n' + FAKE)
        self.installation = {'executable': str(self.program), 'sha256': tart_host.digest(self.program), 'version': '2.43.0',
                             'runOptions': ['--net-fd'], 'baselineCommands': ['exec'],
                             'baselineRunOptions': list(tart_attempt.FLAGS)}
        self.enterContext(patch.object(self.backend.base.tool, 'plan', return_value={
            'action': 'use-existing', 'installation': self.installation, 'platform': {'macOS': '15.4'}}))
        recipe = {'contract': CONTRACT, 'capacity': 2, 'osBuild': '24E248', 'xcodeBuild': '16E140',
                  'xcodePath': '/Xcode.app', 'runnerPath': '/qk-guest', 'runnerSha256': 'a' * 64,
                  'runnerVersion': '1.0', 'accountState': 'pre-consent', 'guiGrants': [], 'template': self.template.name,
                  'ipsw': None}
        recipe_dir = self.here / 'tart-baselines'
        recipe_dir.mkdir()
        (recipe_dir / (VM[1] + '.json')).write_text(json.dumps(recipe))
        with self.registry._changing() as data:
            item = self.registry.find(data, VM)
            item.update(baselineId=tart_baseline.fingerprint(tart_baseline.vm_files(self.template), 'fixture-volume'), baseline={'recipeId': tart_host.plan_id(recipe)})
        self.registration = self.registry.find(self.registry.read(), VM)
        self.workload = execution.Workload(execution.Tree('a' * 40, b''), execution.Tree('b' * 40, b''), (),
                                           'install', isolation.Requirement('clean-vm', VM[1]), (), 1)
        self.registry.adapter = execution.ExecutionAdapter(self.backend, self.workload)
        def start(pid, **kwargs):
            try: os.kill(pid, 0)
            except ProcessLookupError: raise LookupError('gone') from None
            return str(pid)
        self.enterContext(patch.object(host, 'kernel_start', side_effect=start))
        self.addCleanup(self.stop_synthetic_children)

    def stop_synthetic_children(self):
        for child in self.backend.children.values():
            if child.poll() is None: child.kill(); child.wait(timeout=5)
        for links in self.backend.links.values():
            for link in links: link.close()

    def vm(self, name):
        path = self.storage / 'vms' / name
        path.mkdir()
        for file in tart_baseline.FILES: (path / file).write_text('baseline ' + file)
        return path

    def mode(self, name): (self.storage / 'mode').write_text(name)

    def check_originals(self):
        for path in (self.template, self.unrelated):
            self.assertEqual((path / 'disk.img').read_text(), 'baseline disk.img')
            self.assertFalse((path / 'user-marker').exists())

    def attempt(self, mode, *, expect_error=False):
        self.mode(mode)
        claim = self.claim(self.registration)
        with resources.Admission('vm fixture', environment=claim, timeout=10):
            attempt = claim.attempt
            try:
                attempt.prepare(12, workload=self.workload.identity())
                with contextlib.redirect_stdout(io.StringIO()): attempt.run(12)
            except Exception:
                if not expect_error: raise
                attempt.record = environment_attempts.recover(self.registry, attempt.record['id'], timeout=12)
            else:
                if expect_error: self.fail('expected provider failure')
                attempt.dispose(12)
            claim.confirm_end()
        self.check_originals()
        return attempt.record

    def test_a_clone_is_still_owned_after_a_restart_renumbers_its_volume(self):
        path = self.vm('clone')
        now = tart_attempt.incarnation(path)
        earlier = [[device + 1, inode] for device, inode in now]
        record = {'incarnation': earlier, 'volume': 'fixture-volume'}
        self.assertEqual(self.backend.recorded(record, path), earlier)
        for changed in (dict(record, volume=None), dict(record, volume='another-volume'),
                        dict(record, incarnation=[*earlier[:-1], [earlier[-1][0], earlier[-1][1] + 1]]),
                        dict(record, incarnation=[*earlier[:-1], [earlier[-1][0] + 1, earlier[-1][1]]]),
                        {'incarnation': earlier}):
            with self.subTest(changed):
                self.assertEqual(self.backend.recorded(changed, path), now)

    def packaged_project(self, **options):
        project = self.base / 'project'
        project.mkdir()
        config = {'schemaVersion': 1, 'name': 'vm-fixture', 'lanes': {'install': {
            'command': ['/usr/bin/true'], 'isolation': self.workload.requirement._asdict(), 'timeout': 12, **options}},
            'queue': {'lanes': ['install']}}
        (project / 'queuekeeper.json').write_text(json.dumps(config))
        def git(*args):
            subprocess.run(['/usr/bin/git', '-C', str(project), *args], check=True, capture_output=True,
                           env=host_isolation.reduced(os.environ))
        git('init', '-q')
        git('add', '-A')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        workload = execution.package(project, execution.config.TOOLKIT_ROOT, config, 'install', self.workload.requirement, [], 1)
        return project, workload

    def test_local_and_remote_receiver_use_the_tart_provider(self):
        project, workload = self.packaged_project()
        receiving = self.base / 'receiving'
        receiving.mkdir()  # A receiver needs a policy mapping, not a project checkout.
        mac = {'id': self.registry.parent, 'name': 'here', 'ssh': None}
        registration = host.environment_registration(self.registration, self.registry.read()['revision'], 0, 0)
        with patch.object(execution, 'provider_for', return_value=self.backend), contextlib.redirect_stdout(io.StringIO()):
            local, _ = execution.receive(project, mac, registration, workload, '1' * 32)
            real_call = isolated_wire.call
            def synthetic_ssh(command, **options):
                if command[0] != 'ssh': return real_call(command, **options)
                request = json.loads(options['data'])
                with patch.object(isolated_wire, 'read_input', return_value=request), \
                        patch.object(isolated_transport, 'watch_sender'), contextlib.redirect_stdout(io.StringIO()) as output:
                    isolated_transport.main(str(receiving))
                return subprocess.CompletedProcess(command, 0, output.getvalue().encode(), b'')
            with patch.object(isolated_wire, 'call', side_effect=synthetic_ssh):
                distant, _ = isolated_transport.send(project, {**mac, 'ssh': 'synthetic'}, registration, workload, '2' * 32)
        self.assertEqual(local['result'], {'exitCode': 0})
        self.assertEqual(distant['result'], {'exitCode': 0})
        self.assertNotEqual(local['id'], distant['id'])
        for result in (local, distant):
            metrics = result['vmPerformance']
            self.assertGreaterEqual(result['receiverAdmissionSeconds'], 0)
            self.assertEqual(metrics['guestSeconds']['workload'], 0.2)
            for phase in ('baselineBeforeClone', 'clone', 'baselineAfterClone', 'bootControlReady',
                          'guestReadiness', 'workloadTransport', 'collection', 'disposal'):
                self.assertTrue(metrics['phases'][phase]['completed'], phase)
                self.assertGreaterEqual(metrics['phases'][phase]['seconds'], 0)
            self.assertIn('availableBytes', metrics['disk']['beforePrepare'])
            self.assertGreater(metrics['disk']['clone']['clone']['logicalBytes'], 0)
            self.assertGreater(metrics['disk']['clone']['clone']['allocatedBytes'], 0)
            self.assertNotIn('clone', metrics['disk']['disposal'])
            self.assertGreaterEqual(metrics['diskExtrema']['maxCloneAllocatedBytes'],
                                    metrics['disk']['clone']['clone']['allocatedBytes'])
        self.check_originals()

    def test_an_approved_run_gets_its_relay_and_secret_and_leaves_neither_behind(self):
        secret = b'-----BEGIN PRIVATE KEY-----\nMadeUpLineThatIsNoKeyAtAll0123456789ABCDEF\n-----END PRIVATE KEY-----\n'
        key = self.base / 'key.p8'
        key.write_bytes(secret)
        key.chmod(0o600)
        with socket.create_server(('127.0.0.1', 0)) as free: host_named = f'api.example.com:{free.getsockname()[1]}'
        self.workload = dataclasses.replace(self.workload, requirement=isolation.requirement('lane', {
            **self.workload.requirement._asdict(), 'network': [host_named]}))
        project, workload = self.packaged_project()
        mac = {'id': self.registry.parent, 'name': 'here', 'ssh': None}
        registration = host.environment_registration(self.registration, self.registry.read()['revision'], 0, 0)
        self.enterContext(patch.object(execution, 'provider_for', return_value=self.backend))
        self.enterContext(patch.object(tart_relay, 'OUTSIDE', ()))
        # The VM's processes run on this Mac, which has a network of its own and needs no address.
        real, links = tart_relay.Relay, []
        self.enterContext(patch.object(tart_relay, 'Relay', side_effect=lambda network, start, link: (
            links.append(link.type), real(network, start))[1]))
        addresses = self.enterContext(patch.object(tart_relay, 'own_addresses', return_value=[]))

        def receive():
            guest_network.approve(VM[1], workload.project.commit, 'install', [host_named], {'KEY': key}, 60)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as errors:
                result, evidence = execution.receive(project, mac, registration, workload, os.urandom(16).hex())
            self.assertTrue(result['absenceConfirmed'])
            self.assertEqual(guest_network.approvals(), [])
            self.check_originals()
            for path in self.base.rglob('*'):
                if path.is_file() and path != key: self.assertNotIn(b'MadeUpLine', path.read_bytes(), path)
            self.assertNotIn('MadeUpLine', out.getvalue() + errors.getvalue())
            return result, evidence, out.getvalue() + errors.getvalue()

        for mode, ended in (('ok', {'exitCode': 0}), ('assertion', {'exitCode': 1}), ('lost-connection', None)):
            with self.subTest(mode):
                self.mode(mode)
                result, evidence, said = receive()
                self.assertEqual(result['result'], ended)
                log = (Path(evidence['directory']) / 'run.log').read_text()
                self.assertIn('[secret removed]', log)
                self.assertIn('reached nothing; refused evil.example.com:443', log)
        self.mode('ok')
        addresses.return_value = ['127.0.0.1']
        result, _, said = receive()
        self.assertIsNone(result['result'])
        self.assertIn('without the relay', said)
        self.assertIsNone(self.backend.grant)
        self.assertEqual(links, [socket.SOCK_DGRAM] * 4)

    def test_a_run_without_named_hosts_starts_no_relay(self):
        with patch.object(tart_relay, 'Relay', side_effect=AssertionError('a relay')):
            self.assertEqual(self.attempt('ok')['result'], {'exitCode': 0})

    def test_desktop_receiver_keeps_its_guest_lease_through_work_and_restoration(self):
        project, workload = self.packaged_project(foreground=True, display=True, unlockedScreen=True, resource='heavy')
        path = self.here / 'tart-baselines' / (VM[1] + '.json')
        recipe = {**json.loads(path.read_text()), **profile('books'), 'contract': dict(CONTRACT, gui=True)}
        path.write_text(json.dumps(recipe))
        with self.registry._changing() as data:
            item = self.registry.find(data, VM)
            item.update(contract=recipe['contract'], baseline={'recipeId': tart_host.plan_id(recipe),
                                                               'desktopProtocol': 'desktop-v1-books'})
        registration = host.environment_registration(item, data['revision'], 0, 0)
        mac = {'id': self.registry.parent, 'name': 'here', 'ssh': None}
        transport = self.backend.guest

        def guest(attempt, record, args, **options):
            self.assertNotEqual(attempt['parentId'], attempt['name'])
            if list(args) == ['/qk-guest', 'baseline-probe']:
                facts = json.loads(transport(attempt, record, args, **options).stdout)
                facts.update(gui=True, guiGrants=recipe['guiGrants'], accountState='signed-out')
                return subprocess.CompletedProcess(args, 0, isolated_wire.pack(facts), b'')
            if args == ['/qk-guest', 'desktop-v1']:
                return login.endpoint(args, **options)
            if args == ['/qk-guest', 'desktop-work-v1']:
                request = json.loads(options['data'])
                login.work = request['desktop']
                self.assertEqual(login.work['session'], 'guest-login')
                self.assertEqual(login.work['attempt'], attempt['id'])
                self.assertEqual(login.work['lease'], record['desktopLease'])
                self.assertIn('guest_main', request['bootstrap'])
                self.assertEqual(login.calls[-1], 'before-work')
                login.calls.append('work')
                if fault == 'lingering':
                    key = 'ab' * 32
                    frame = dict(challenge=request['challenge'], attempt=attempt['id'], workload=workload.identity(),
                                 exitCode=0, files={'run.log': isolated_wire.bytes_out(b'phase swift test'),
                                                    'source.json': isolated_wire.bytes_out(b'{"outcome":"passed","tests":{"executed":1}}')})
                    with patch.dict(record['recipe'], desktopService={'key': key}):
                        for message in (frame, {'error': 'work-not-quiescent', 'left': ['child']}):
                            envelope = guest_desktop.desktop_service.seal(key, message)
                            options['on_output']('stdout', isolated_wire.pack(envelope) + b'\n')
                    self.fail('accepted lingering child')
                # Only the synthetic guest executable sees a workload.
                return transport(attempt, record, ['/usr/bin/env', 'fixture'], **options)
            return transport(attempt, record, args, **options)

        with patch.object(execution, 'provider_for', return_value=self.backend), \
                patch.object(self.backend, 'guest', side_effect=guest), \
                patch.object(tart_attempt, 'INPUT_PART', 1 << 30), contextlib.redirect_stdout(io.StringIO()):
            for fault, change in [(None, {}), ('inspect', {'prompt': 'automation'}),
                                  ('after-work', {'held': False}), ('restore', {'voiceRestored': False}),
                                  ('interrupted', {}), ('lingering', {})]:
                login = Login('books', fault, **change)
                self.mode('lost-connection' if fault == 'interrupted' else 'ok')
                with self.subTest(fault=fault), contextlib.redirect_stderr(io.StringIO()) as errors:
                    result, evidence = execution.receive(project, mac, registration, workload, os.urandom(16).hex())
                    if fault == 'lingering':
                        self.assertIn('still running when it ended: child', errors.getvalue())
                        directory = Path(evidence['directory'])
                        self.assertNotIn('source', evidence)
                        self.assertFalse((directory / 'source.json').exists())
                        self.assertEqual((directory / 'run.log').read_bytes(), b'phase swift test')
                    self.assertTrue(result['absenceConfirmed'])
                    self.assertEqual(result['result'], None if fault else {'exitCode': 0})
                    self.assertEqual(login.calls[-1], 'restore')
                    if fault == 'inspect':
                        self.assertNotIn('work', login.calls)
                        self.assertIn('review Automation', errors.getvalue())
                    else: self.assertIn('work', login.calls)
                    self.check_originals()

    def test_fresh_desktop_doctor_retains_independent_scenario_facts(self):
        from queuekeeper import environment_doctor
        for mode in ("books", "picker"):
            recipe = profile(mode)
            contract = dict(CONTRACT, gui=True, mode=host.FRESH_MODE)
            attempt = {"contract": contract, "provisioningId": "c" * 64,
                       "identity": "guest", "marker": "runner"}
            record = {"recipe": recipe, "installation": self.installation}
            login = Login(mode)

            @contextlib.contextmanager
            def console(*args):
                with guest_desktop.Desktop(recipe, "fixture-attempt", login.endpoint,
                                           time.monotonic() + host_isolation.stretched(120)).guarded() as desktop:
                    yield desktop

            with (patch.object(self.backend, "record", return_value=record),
                  patch.object(self.backend, "owned"),
                  patch.object(self.backend, "verify_guest"),
                  patch.object(self.backend, "console", side_effect=console)):
                measured = self.backend.probe(attempt, timeout=120)
            self.assertEqual(measured["unknownGuestFacts"], list(host.UNKNOWN_FRESH_FACTS))
            self.assertTrue(measured["desktopVerified"])
            self.assertEqual(measured["pickerVerified"], mode == "picker")
            self.assertEqual(environment_doctor.probe_facts(attempt, measured, picker=mode == "picker"),
                             self.installation["version"])
            with self.assertRaises(environment_doctor.ProbeRefusal):
                environment_doctor.probe_facts(attempt, dict(measured, desktopVerified=False), picker=mode == "picker")

    def test_guest_bootstrap_stages_private_trees_and_frames_evidence(self):
        _, workload = self.packaged_project()
        developer = '/Xcode.app/Contents/Developer'
        payload = isolated_wire.pack({'challenge': 'fixture-challenge', 'attempt': 'fixture-attempt',
                                      'workload': isolated_wire.encode(workload), 'timeout': 30, 'developer': developer})

        def synthetic_guest_command(command, **options):
            cwd = options['cwd']
            selected = isolated_wire.decode(json.loads(options['data']))
            self.assertEqual(selected.identity(), workload.identity())
            self.assertEqual(execution.revision(cwd, 'HEAD'), workload.project.commit)
            self.assertEqual(execution.revision(cwd.parent / 'toolkit', 'HEAD'), workload.toolkit.commit)
            self.assertTrue(Path(options['env']['HOME']).is_dir())
            self.assertEqual(options['env']['DEVELOPER_DIR'], developer)
            python_bin = Path(options['env']['PATH'].split(':')[0])
            self.assertEqual(list(python_bin.iterdir()), [python_bin / 'python3'])
            self.assertEqual((python_bin / 'python3').readlink(), Path(sys.executable))
            interpreter = subprocess.run(['/usr/bin/env', 'python3', '-I', '-c',
                                          'import os, sys; print(os.path.realpath(sys.executable))'],
                                         env=options['env'], capture_output=True, text=True, check=True)
            self.assertEqual(interpreter.stdout.strip(), os.path.realpath(sys.executable))
            self.assertNotIn('SSH_AUTH_SOCK', options['env'])
            self.assertTrue(options['quiescent'])
            logs = cwd / '.build/queuekeeper/install'
            logs.mkdir(parents=True)
            (logs / 'run.log').write_text('synthetic command output')
            (logs / 'source.json').write_text(json.dumps({'outcome': 'passed'}))
            options['on_output']('stdout', b'synthetic output\n')
            return subprocess.CompletedProcess(command, 0, b'', b'')

        with patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(payload))), \
                patch.object(sys, 'path', list(sys.path)), patch.object(isolated_wire, 'call', side_effect=synthetic_guest_command), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            tart_guest.main()
        frames = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(frames), 2)
        self.assertEqual(isolated_wire.bytes_in(frames[0]['data']), b'synthetic output\n')
        self.assertEqual(frames[-1]['exitCode'], 0)
        self.assertEqual(frames[-1]['workload'], workload.identity())
        self.assertEqual(isolated_wire.bytes_in(frames[-1]['files']['run.log']), b'synthetic command output')

    def test_fresh_clone_after_interruption_and_real_assertion(self):
        first = self.attempt('lost-connection', expect_error=True)
        self.assertIsNone(first['result'])
        self.assertEqual((Path(first['evidence']['directory']) / 'run.log').read_text(), 'test output\n')
        second = self.attempt('ok')
        self.assertEqual(second['result'], {'exitCode': 0})
        self.assertNotEqual(first['name'], second['name'])
        failed = self.attempt('assertion')
        self.assertEqual(failed['result'], {'exitCode': 1})
        self.assertEqual({item.name for item in self.backend.base.vms.iterdir()}, {self.template.name, self.unrelated.name})
        self.assertTrue(all(any(event['state'] == state for event in second['history']) for state in ('ready', 'running', 'disposing')))

    def test_packaged_runner_contract_is_checked_before_each_fresh_attempt(self):
        path = self.here / "tart-baselines" / (VM[1] + ".json")
        recipe = json.loads(path.read_text())
        recipe.update(runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH)
        path.write_text(json.dumps(recipe))
        path.chmod(0o600)
        with self.registry._changing() as data:
            item = self.registry.find(data, VM)
            item["baseline"]["recipeId"] = tart_host.plan_id(recipe)
        self.registration = self.registry.find(self.registry.read(), VM)
        transport = self.backend.guest
        def guest(attempt, record, args, **options):
            mode = (self.storage / "mode").read_text()
            if args[0] == "/usr/bin/otool":
                dependency = "@rpath/leak.dylib" if mode == "unknown-dependency" else "/usr/lib/libSystem.B.dylib"
                output = f"runner:\n {dependency} (compatibility version 1.0.0, current version 1.0.0)"
                return subprocess.CompletedProcess(args, 0, output.encode(), b"")
            if args[0] == "/usr/bin/codesign":
                return subprocess.CompletedProcess(args, 0, b"", b"")
            if args[0] == tart_runner.GUEST_PATH:
                result = transport(attempt, record, ["/qk-guest", *args[1:]], **options)
                observed = json.loads(result.stdout)
                observed["runnerVersion"] = tart_runner.RUNNER_VERSION
                if mode == "unknown-account": observed["personalAccounts"] = None
                return subprocess.CompletedProcess(args, result.returncode, json.dumps(observed).encode(), result.stderr)
            return transport(attempt, record, args, **options)
        with patch.object(self.backend, "guest", side_effect=guest):
            self.assertIsNone(self.attempt("unknown-account", expect_error=True)["result"])
            self.assertIsNone(self.attempt("unknown-dependency", expect_error=True)["result"])
            failed = self.attempt("assertion")
            passed = self.attempt("ok")
        self.assertEqual(failed["result"], {"exitCode": 1})
        self.assertEqual(passed["result"], {"exitCode": 0})
        self.assertNotEqual(failed["name"], passed["name"])
        self.check_originals()

    def test_fresh_provisioned_attempts_refuse_drift_and_retry_in_distinct_guests(self):
        self.fresh_provisioned_attempts()

    def test_system_keychain_policy_rechecks_all_categories_on_each_attempt(self):
        self.fresh_provisioned_attempts(allow_system=True)

    def fresh_provisioned_attempts(self, allow_system=False):
        from types import SimpleNamespace
        from queuekeeper_mac_desktop import tart_bootstrap
        original = self.template
        recipe_path = self.here / "tart-baselines" / (VM[1] + ".json")
        recipe = json.loads(recipe_path.read_text())
        runner = recipe_path.parent / tart_runner.RUNNER_VERSION
        runner.write_bytes(b"synthetic compiled runner")
        image = self.base / "approved.ipsw"
        image.write_bytes(b"synthetic restore")
        recipe.update(contract=dict(CONTRACT, mode=host.FRESH_MODE), template=None, capacity=1,
                      runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                      runnerSha256=tart_host.digest(runner), accountState="unknown", guiGrants=None,
                      ipsw={"path": str(image), "sha256": tart_host.digest(image)})
        if allow_system:
            recipe["contract"]["systemKeychain"] = host.SYSTEM_KEYCHAIN_POLICY
        recipe_path.write_text(json.dumps(recipe))
        recipe_path.chmod(0o600)
        self.installation["runOptions"].append("--dir")
        observed = {"runnerVersion": tart_runner.RUNNER_VERSION, "diagnosticProtocol": 1,
                    "testIdentity": "confirmed", "visibleFileKeysEmpty": "unknown", "primaryConsole": "loginwindow",
                    "localMounts": "confirmed", "noRoutableAddresses": "confirmed", "transportParent": "confirmed",
                    "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                    "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"}
        if allow_system:
            observed["visibleFileKeysEmpty"] = "refused"
        keychains = {"system": "private-key-present", "testLogin": "not-listed", "other": "not-listed"}
        manifest = recipe_path.parent / (VM[1] + "-bootstrap.json")
        approved = {}
        for key in tart_bootstrap.FILES:
            file = self.base / ("approved-" + key)
            file.write_text("synthetic " + key)
            approved[key] = {"path": str(file), "sha256": tart_host.digest(file)}
        manifest.write_text(json.dumps(approved))
        manifest.chmod(0o600)
        materials = tart_bootstrap.public(tart_bootstrap.approved(self.here, VM[1]))
        base = self.backend.base

        def apply(**changes):
            request = {"profile": VM[1], "ipsw": None, "template": recipe["template"], **changes}
            plan = base.plan(request)
            self.assertNotEqual(plan["action"], "pending", plan)
            return base.apply(request, tart_host.plan_id(plan))

        @contextlib.contextmanager
        def running(plan, name):
            def read(*args, timeout=60):
                if args == ("/usr/bin/id", "-u"): return "501"
                if args == ("/usr/bin/id", "-Gn"): return "staff"
                if args == ("/usr/bin/id", "-un"): return "qk-test"
                if args == ("/usr/bin/sw_vers", "-buildVersion"): return recipe["osBuild"]
                if args == ("/usr/bin/sw_vers", "-productVersion"): return "15.4"
                if args[0] == "/usr/bin/env":
                    if args[-3] == tart_runner.KEYCHAIN_DETAIL:
                        self.assertEqual(timeout, 165)
                        return json.dumps(keychains)
                    self.assertEqual(args[:5], ("/usr/bin/env", "-i",
                        "PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "python3", "-I"))
                    return "True"
                if args[-1] == "-version": return "Xcode 16.3\nBuild version 16E140"
                if args[-1] == "-checkFirstLaunchStatus" or args[0] == "/usr/bin/codesign": return ""
                if args[-1] == tart_bootstrap.AGENT_PATH: return materials[tart_bootstrap.FILES["agent"]]["sha256"] + "  agent"
                if args[-1].endswith(tart_bootstrap.DAEMON_NAME): return materials[tart_bootstrap.DAEMON_NAME]["sha256"] + "  daemon"
                if args[0] == "/usr/bin/shasum": return recipe["runnerSha256"] + "  runner"
                if args[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)"
                if args[-1] == "baseline-diagnostics": return json.dumps(observed)
                if args[-1] == host.FRESH_MODE: return json.dumps(dict(observed, mode=host.FRESH_MODE))
                self.fail("unexpected synthetic guest command")
            yield read

        with (patch.object(tart_baseline, "restore_image", return_value=dict(recipe["ipsw"], os="15.4",
                    build=recipe["osBuild"], size=image.stat().st_size)),
              patch.object(tart_baseline.shutil, "disk_usage", return_value=SimpleNamespace(free=100 << 30)),
              patch.object(remote, "here_unfit", return_value=None),
              patch.object(base, "operator_console", return_value=True),
              patch.object(base, "attended_guest"),
              patch.object(base, "running_guest", side_effect=running),
              patch.object(tart_baseline.wire, "call", return_value=SimpleNamespace(returncode=0, stdout=b"installed"))):
            candidate = base.vm(apply(ipsw="approved")["template"])
            recipe["template"] = candidate.name
            recipe_path.write_text(json.dumps(recipe))
            self.assertEqual(apply(bootstrap=True)["action"], "attended")
            self.assertEqual(apply(stage=True)["action"], "attended")
            self.assertEqual(apply()["action"], "ready")
        self.template = candidate
        proof = self.registry.find(self.registry.read(), VM)["baseline"]["provisioningId"]
        origin = base.managed_origin(candidate.name, VM[1])
        self.assertEqual((original / "disk.img").read_text(), "baseline disk.img")
        self.registration = self.registry.find(self.registry.read(), VM)
        self.workload = execution.Workload(self.workload.project, self.workload.toolkit, (), "install",
                                           isolation.Requirement("clean-vm", VM[1], host.FRESH_MODE,
                                                                 recipe["contract"].get("systemKeychain")), (), 1)
        self.registry.adapter = execution.ExecutionAdapter(self.backend, self.workload)
        transport = self.backend.guest

        def guest(attempt, record, args, **options):
            mode = (self.storage / "mode").read_text()
            if args[0] == "/usr/bin/otool":
                value = "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)"
            elif args[0] == "/usr/bin/codesign" or args[-1] == "-checkFirstLaunchStatus":
                value = ""
            elif args == ("/usr/bin/id", "-un"):
                value = "qk-test"
            elif args[-1].endswith(tart_bootstrap.DAEMON_NAME):
                value = materials[tart_bootstrap.DAEMON_NAME]["sha256"] + "  daemon"
            elif args[-1] == tart_bootstrap.AGENT_PATH:
                value = materials[tart_bootstrap.FILES["agent"]]["sha256"] + "  agent"
            elif args[0] == "/usr/bin/shasum":
                value = recipe["runnerSha256"] + "  runner"
            elif args[0] == tart_runner.GUEST_PATH:
                facts = dict(observed, transportParent="unknown" if mode == "unknown-parent" else "confirmed")
                if args[-1] == host.FRESH_MODE:
                    facts["mode"] = host.FRESH_MODE
                value = json.dumps(facts)
            elif allow_system and args[0] == "/usr/bin/env" and args[-3] == tart_runner.KEYCHAIN_DETAIL:
                value = json.dumps(dict(keychains, other="private-key-present" if mode == "other-key" else "not-listed"))
            else:
                return transport(attempt, record, args, **options)
            return subprocess.CompletedProcess(args, 0, value.encode(), b"")

        with patch.object(self.backend, "guest", side_effect=guest):
            refused = self.attempt("unknown-parent", expect_error=True)
            if allow_system:
                other_refused = self.attempt("other-key", expect_error=True)
                self.assertIsNone(other_refused["result"])
            failed = self.attempt("assertion")
            passed = self.attempt("ok")
        self.assertIsNone(refused["result"])
        self.assertEqual(failed["result"], {"exitCode": 1})
        self.assertEqual(passed["result"], {"exitCode": 0})
        self.assertEqual(len({refused["name"], failed["name"], passed["name"]}), 3)
        self.assertEqual(host.attempt_public(passed)["provisioningId"], proof)
        if allow_system:
            self.assertEqual(host.attempt_public(passed)["systemKeychain"], host.SYSTEM_KEYCHAIN_POLICY)
        self.check_originals()
        origin["freshProvisioning"]["events"].pop()
        self.backend.base.write_origin(candidate.name, origin)
        with self.assertRaisesRegex(ValueError, "fresh-provisioning"):
            self.backend.inspect("tart", candidate.name)

    def test_provider_failures_retire_without_a_verdict(self):
        for mode in ('clone-fail', 'boot-fail', 'wrong-identity', 'missing-runner', 'network-fail', 'wrong-result', 'export-fail'):
            with self.subTest(mode=mode):
                result = self.attempt(mode, expect_error=True)
                self.assertEqual(result['state'], 'released')
                self.assertIsNone(result['result'])
                phases = result['vmPerformance']['phases']
                self.assertIn('prepare', phases)
                if mode == 'clone-fail':
                    self.assertFalse(phases['clone']['completed'])
                    self.assertNotIn('bootControlReady', phases)

    def test_a_large_workload_arrives_in_parts(self):
        # Tart 2.43.0 drops a connection that sends more than about 32 MB (openai/tart#1492).
        with patch.object(tart_attempt, 'INPUT_PART', 200):
            self.assertEqual(self.attempt('ok')['result'], {'exitCode': 0})
            failed = self.attempt('input-fail', expect_error=True)
        self.assertIsNone(failed['result'])
        self.assertEqual(failed['state'], 'released')

    def test_the_command_that_reads_a_large_input_is_exact_and_leaves_no_file(self):
        def guest(attempt, record, args, *, timeout, data, canceled, interactive):
            return subprocess.run(args, input=data, capture_output=True, timeout=timeout)
        payload = os.urandom(1000)
        with patch.object(tart_attempt, 'INPUT_PART', 300), patch.object(self.backend, 'guest', side_effect=guest) as sent:
            command = self.backend.deliver({}, {}, ['/bin/sh', '-c', 'echo $$; exec /bin/cat', 'a b'], payload,
                                           time.monotonic() + waiting.stretched(60), lambda: False)
        self.assertEqual(sent.call_count, 4)
        path = Path(command[4])
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as child:
            pid, received = child.stdout.read().split(b'\n', 1)
            self.assertEqual((int(pid), received), (child.pid, payload))
        self.assertFalse(path.exists())

    def test_startup_refusal_retains_bounded_output_without_a_verdict(self):
        ended = self.attempt("startup-refused")
        self.assertEqual(ended["state"], "released")
        self.assertTrue(ended["absenceConfirmed"])
        self.assertIsNone(ended["result"])
        self.assertFalse(ended["evidence"]["valid"])
        self.assertEqual((Path(ended["evidence"]["directory"]) / "run.log").read_bytes(), b"test output\n")

    def test_workload_cancellation_discards_the_guest(self):
        def canceled():
            return signal.SIGTERM if any((path / 'user-marker').exists() for path in self.backend.base.vms.iterdir()) else None
        with patch.object(processes, 'requested', side_effect=canceled):
            ended = self.attempt('work-cancel', expect_error=True)
        self.assertEqual(ended['state'], 'released')
        self.assertIsNone(ended['result'])
        self.assertEqual(self.attempt('ok')['result'], {'exitCode': 0})

    def test_boot_timeout_fences_the_supervised_process(self):
        with patch.object(tart_attempt, 'BOOT_LIMIT', 0.4):
            result = self.attempt('boot-timeout', expect_error=True)
        self.assertEqual(result['state'], 'released')
        self.assertIsNone(result['result'])
        self.assertFalse(self.backend.children)

    def test_uncertain_delete_retains_the_reservation(self):
        self.mode('delete-fail')
        claim = self.claim(self.registration)
        with self.assertRaises(processes.Unconfirmed), resources.Admission('vm fixture', environment=claim, timeout=10):
            attempt = claim.attempt
            attempt.prepare(12, workload=self.workload.identity())
            with contextlib.redirect_stdout(io.StringIO()): attempt.run(12)
            attempt.dispose(12)
        kept = self.registry.attempt(attempt.record['id'])
        self.assertEqual(kept['state'], 'quarantined')
        self.assertFalse(kept['vmPerformance']['phases']['disposal']['completed'])
        self.assertIsNone(kept['result'])
        self.assertTrue((self.backend.base.vms / kept['name']).is_dir())
        self.check_originals()
        self.mode('ok')
        recovered = environment_attempts.recover(self.registry, kept['id'], timeout=12)
        self.assertEqual(recovered['state'], 'released')
        self.assertEqual(recovered['vmPerformance']['phases']['disposal']['calls'], 2)
        self.assertTrue(recovered['vmPerformance']['phases']['disposal']['completed'])
        self.assertIsNone(recovered['result'])

    def test_renamed_clone_is_not_deleted_as_an_unrelated_vm(self):
        claim = self.claim(self.registration)
        with self.assertRaises(processes.Unconfirmed), resources.Admission('vm fixture', environment=claim, timeout=10):
            attempt = claim.attempt
            attempt.prepare(12, workload=self.workload.identity())
            with contextlib.redirect_stdout(io.StringIO()): attempt.run(12)
            record = attempt.record
            self.backend.cli(self.installation, 'stop', record['name'], timeout=5)
            self.backend.children[record['id']].wait(timeout=5)
            original = self.backend.base.vm(record['name'])
            renamed = self.backend.base.vm('renamed-clone')
            original.rename(renamed)
            attempt.dispose(12)
        self.assertTrue(renamed.is_dir())
        self.assertNotIn('delete ', (self.storage / 'calls').read_text())
        self.check_originals()
        renamed.rename(original)
        recovered = environment_attempts.recover(self.registry, record['id'], timeout=12)
        self.assertEqual(recovered['state'], 'released')

    def test_a_start_reads_the_original_once_and_again_only_if_its_files_changed(self):
        """vocaro/queuekeeper#736."""
        disk, run, digest = self.template / 'disk.img', self.backend.base.cli, tart_baseline.tart.digest
        reads = []

        def counted(path, **options):
            if path == disk: reads.append(path)
            return digest(path, **options)

        def around_clone(before=None, after=None):
            def cli(install, *words, **options):
                if words[0] == 'clone' and before: before()
                result = run(install, *words, **options)
                if words[0] == 'clone' and after: after()
                return result
            return patch.object(self.backend.base, 'cli', side_effect=cli)

        def rewrite(text):
            def write():
                times = disk.stat()
                disk.write_text(text)
                os.utime(disk, ns=(times.st_atime_ns, times.st_mtime_ns))
            return write

        with patch.object(tart_baseline.tart, 'digest', side_effect=counted):
            self.assertEqual(self.attempt('ok')['result'], {'exitCode': 0})
            self.assertEqual(len(reads), 1)
            # Written with the same bytes and its old modification time, it is read again and still the original.
            with around_clone(after=rewrite('baseline disk.img')):
                self.assertEqual(self.attempt('ok')['result'], {'exitCode': 0})
            self.assertEqual(len(reads), 3)
            for moment in ('before', 'after'):
                with self.subTest(moment), around_clone(**{moment: rewrite('baseline disk.imG')}):
                    claim = self.claim(self.registration)
                    with resources.Admission('vm fixture', environment=claim, timeout=10):
                        with self.assertRaisesRegex(ValueError, 'baseline changed during cloning'):
                            claim.attempt.prepare(12, workload=self.workload.identity())
                        rewrite('baseline disk.img')()
                        claim.attempt.record = environment_attempts.recover(
                            self.registry, claim.attempt.record['id'], timeout=12)
                        claim.confirm_end()

    def test_altered_baseline_never_clones(self):
        (self.template / 'disk.img').write_text('changed')
        with self.assertRaises(ValueError), resources.Admission('vm fixture', environment=self.claim(self.registration), timeout=10):
            self.fail('altered baseline admitted')
        self.assertNotIn('clone ', (self.storage / 'calls').read_text())
