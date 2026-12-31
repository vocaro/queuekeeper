"""The complete trusted isolation route uses a disposable synthetic provider only."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import pickle
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import host_isolation
from queuekeeper import cli, environment_attempts, isolated_execution as execution, isolated_transport, isolated_wire, isolation, merge_queue, offload_host as host, remote, resources
from test_support import toolkit
from test_support.environments import AdmissionMac, Provider, DEFINITION
from queuekeeper import isolation_receipts


REQUIREMENT = {'kind': 'clean-vm', 'profile': 'books-ui-v1'}
GUEST_SCRIPT = '''
import json, os, pickle, sys
from pathlib import Path
import host_isolation
from queuekeeper import isolated_execution
root = Path(sys.argv[1])
with (root / 'workload').open('rb') as stream: workload = pickle.load(stream)
environment = json.loads((root / 'environment').read_text())
# Keep the test's own stand-ins and private host operations. All project paths and pins
# are the staged ones, and no synthetic supervisor admission descriptor is passed.
for name in ('PATH', 'HEAVY_SLOT_DIR', 'QUEUEKEEPER_GATE_LOCK_FILE'):
    environment.pop(name, None)
os.environ.update(environment)
with host_isolation.unrecorded():
    raise SystemExit(isolated_execution.guest_main(workload, root))
'''


class Receiver(Provider):
    provider_version = "fixture-v1"

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.wrong = False
        self.missing = False
        self.uncertain = False
        self.write_back = False
        self.interrupt = False
        self.markers = []
        self.output = ""
        self.resource = None
        self.events = []

    def step(self, operation, timeout):
        assert 0 < timeout <= 86400
        self.events.append(operation)

    def create(self, attempt, *, timeout):
        self.step("create", timeout)
        self.resource = {"name": attempt["name"], "marker": attempt["marker"],
                         "identity": "synthetic-" + attempt["id"], "state": "stopped"}
        return self.resource["identity"]

    def observe(self, attempt, *, timeout):
        self.step("observe", timeout)
        absent = {"state": "absent", **{name: attempt[name] for name in ("name", "marker", "identity")}}
        return dict(self.resource or absent, quiescent=True)

    def compare(self, attempt):
        assert self.resource and all(self.resource[name] == attempt[name] for name in ("name", "marker", "identity"))

    def dispose(self, attempt, *, timeout):
        self.compare(attempt)
        self.step("dispose", timeout)
        if not self.uncertain: self.resource = None

    def run_workload(self, attempt, workload, *, timeout, canceled, emit):
        self.compare(attempt)
        self.step('run', timeout)
        self.workload = workload
        self.directory = self.base / attempt['id']
        self.directory.mkdir()
        environment = execution.stage(self.directory, workload)
        self.environment = environment
        (self.directory / 'workload').write_bytes(pickle.dumps(workload))
        (self.directory / 'environment').write_text(json.dumps(environment))
        staged = self.directory / 'toolkit'
        ran = subprocess.run([sys.executable, '-c', GUEST_SCRIPT, str(self.directory)], cwd=self.directory / 'project',
                             env=host_isolation.reduced(environment, PYTHONPATH=str(staged / 'src/python') + os.pathsep +
                                                        str(staged / 'tests')), capture_output=True, text=True,
                             timeout=timeout)
        self.output = ran.stdout + ran.stderr
        emit({"stream": "stdout", "text": ran.stdout})
        emit({"stream": "stderr", "text": ran.stderr})
        # Fixture markers are ignored by Git, and evidence comes from the normal CLI path.
        sentinel = self.directory / 'project' / 'seen'
        self.markers = sentinel.read_text().splitlines() if sentinel.exists() else []
        if self.interrupt: raise TimeoutError('synthetic stopped job')
        return {'exitCode': ran.returncode}

    def collect_workload(self, attempt, *, timeout):
        self.compare(attempt)
        self.step('collect', timeout)
        directory = self.directory / 'project/.build/queuekeeper' / self.workload.lane
        files = execution.collect_files(directory, root=self.directory)
        if self.write_back: files['../project-tracked'] = b'overwrite'
        if self.missing: files.pop('source.json', None)
        return {'attempt': 'stale' if self.wrong else attempt['id'], 'workload': self.workload.identity(), 'files': files}


class Boundary(AdmissionMac):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(toolkit.snapshot())

    def setUp(self):
        super().setUp()
        self.root = self.base / 'candidate'
        self.root.mkdir()
        self.sibling = self.base / 'inputs'
        self.sibling.mkdir()
        self.git(self.sibling, 'init', '-q')
        (self.sibling / 'data').write_text('pinned')
        self.commit(self.sibling)
        self.pin = self.git(self.sibling, 'rev-parse', 'HEAD')
        self.git(self.root, 'init', '-q')
        self.project = {'schemaVersion': 1, 'name': 'synthetic', 'plugins': [{'module': 'sentinel', 'path': 'hooks'}],
                        'siblings': {'inputs': {'revision': self.pin, 'variable': 'SIBLING_INPUT'}},
                        'lanes': {'install': {'command': [sys.executable, 'work.py', 'test'], 'timeout': 120,
                                               'compileFirst': [sys.executable, 'work.py', 'build'],
                                               'isolation': REQUIREMENT},
                                  'provision': {'command': [sys.executable, 'work.py', 'setup']}},
                        'queue': {'lanes': ['install']}}
        (self.root / 'queuekeeper.json').write_text(json.dumps(self.project))
        (self.root / '.gitignore').write_text('seen\n.build/\n__pycache__/\n')
        (self.root / 'work.py').write_text('''import os, sys
from pathlib import Path
assert Path(os.environ['SIBLING_INPUT'], 'data').read_text() == 'pinned'
assert 'SSH_AUTH_SOCK' not in os.environ and 'GH_TOKEN' not in os.environ
with Path('seen').open('a') as stream: print(sys.argv[1], file=stream)
if sys.argv[1] == 'test': print('Ran 1 test in 0.01s')
''')
        (self.root / 'hooks').mkdir()
        (self.root / 'hooks/sentinel.py').write_text('''from contextlib import contextmanager
from pathlib import Path
from queuekeeper import plugins

def mark(word):
    with (Path(__file__).resolve().parents[1] / 'seen').open('a') as stream: print(word, file=stream)
mark('import')
def prepare(root, settings): mark('prepare')
@contextmanager
def around(commands, root):
    try: yield
    finally: mark('cleanup')
def register():
    plugins.PREPARE_LANE.append(prepare)
    plugins.AROUND_RUN.append(around)
''')
        self.commit(self.root)
        # The chosen sibling commit stays pinned even if its checkout advances.
        (self.sibling / 'data').write_text('new')
        self.commit(self.sibling)
        self.backend = Receiver(self.base)
        self.mac = {'name': 'here', 'ssh': None, 'id': self.registry.parent}
        self.enterContext(patch.object(execution, 'provider_for', return_value=self.backend))
        self.enterContext(patch.dict(os.environ, {'SSH_AUTH_SOCK': '/host-only', 'GH_TOKEN': 'host-secret'}))

    def git(self, root, *words):
        return subprocess.run(['/usr/bin/git', '-C', str(root), *words], check=True, capture_output=True,
                              text=True, env=host_isolation.reduced(os.environ)).stdout.strip()

    def commit(self, root):
        self.git(root, 'add', '-A')
        self.git(root, '-c', 'user.email=test@example.com', '-c', 'user.name=Test', 'commit', '-qm', 'fixture')

    def place(self, mac):
        return remote.EnvironmentPlacement([(0, 0, mac, self.first)], [], [])

    def invoke(self, *words, mac=None):
        with patch.object(remote, 'isolated_placement', return_value=self.place(mac or self.mac)), \
                contextlib.redirect_stdout(StringIO()), host_isolation.unrecorded():
            return cli.main(['--project', str(self.root), *words])

    def test_project_cap_counts_pending_across_lanes_worktrees_and_parents(self):
        from types import SimpleNamespace
        common = remote.store(self.root)
        sibling = self.base / "linked-worktree"
        separate = self.base / "second-project"
        remote_mac = dict(self.mac, name="worker", ssh="fixture-peer", id="other-parent")
        policy = {"placement": "either", "maxConcurrent": 1}
        def workload(lane):
            return SimpleNamespace(lane=lane, identity=lambda: {"lane": lane, "project": "a" * 40,
                                    "toolkit": "b" * 40, "isolation": "clean-vm:books-ui-v1", "arguments": []})
        def store(root):
            return self.base / "second-store" if root == separate else common
        with patch.object(remote, "store", side_effect=store), \
                patch.object(remote.farm, "read", return_value=[remote_mac]), \
                patch.object(remote, "environment_attempt", return_value=None) as lookup:
            first, _ = isolation_receipts.begin(self.root, self.mac, self.first, workload("one"), "a" * 32,
                                                vm_policy=policy)
            with self.assertRaises(isolation_receipts.ProjectBusy):
                isolation_receipts.begin(sibling, remote_mac, self.first, workload("two"), "b" * 32,
                                         vm_policy=policy)
            self.assertTrue(lookup.called)
            with self.assertRaises(isolation_receipts.ProjectBusy):
                isolation_receipts.begin(sibling, remote_mac, self.first, workload("three"), "f" * 32)
            with self.assertRaisesRegex(isolation_receipts.Pending, "already has a receipt"):
                isolation_receipts.begin(self.root, self.mac, self.first, workload("one"), "a" * 32,
                                         vm_policy=policy)
            other, _ = isolation_receipts.begin(separate, remote_mac, self.first, workload("one"), "c" * 32,
                                                vm_policy=policy)
            self.assertTrue(other.exists())
            self.assertEqual(isolation_receipts.project_usage(sibling), 1)
            self.assertEqual(isolation_receipts.project_usage(separate), 1)
            self.assertEqual(json.loads(first.read_text())["state"], "pending")
            lookup.return_value = {"state": "released", "id": "d" * 32, "absenceConfirmed": True}
            next_attempt, _ = isolation_receipts.begin(sibling, remote_mac, self.first, workload("two"), "e" * 32,
                                                        vm_policy=policy)
            self.assertTrue(next_attempt.exists())
            self.assertEqual(json.loads(first.read_text())["state"], "released")

    def test_local_and_remote_run_the_same_guest_bootstrap(self):
        for distant in (False, True):
            with self.subTest(distant=distant):
                mac = {**self.mac, 'ssh': 'synthetic'} if distant else self.mac
                with patch.object(execution, 'transport_for', return_value=execution.receive):
                    status = self.invoke('remote', 'run', '--host', 'synthetic', '--expect', '1', 'install', mac=mac) if distant else \
                        self.invoke('run', '--here', '--expect', '1', 'install')
                self.assertEqual(status, 0, self.backend.output)
                for marker in ('import', 'prepare', 'setup', 'build', 'test', 'cleanup'):
                    self.assertIn(marker, self.backend.markers, self.backend.output)
                self.assertFalse((self.root / 'seen').exists())
                self.assertFalse((self.root / '.build').exists())
                self.assertNotIn('SSH_AUTH_SOCK', self.backend.environment)
                self.assertNotIn('GH_TOKEN', self.backend.environment)
                self.assertNotIn('QUEUEKEEPER_RESOURCE_TOKEN', self.backend.environment)
        self.assertEqual(self.backend.events.count('dispose'), 2)

    def test_guest_stage_accepts_the_system_temporary_directory_alias(self):
        storage = self.base / "guest-storage"
        storage.mkdir()
        alias = self.base / "guest-alias"
        alias.symlink_to(storage, target_is_directory=True)
        self.backend.base = alias
        self.assertEqual(self.invoke("run", "--here", "--expect", "1", "install"), 0, self.backend.output)
        self.assertIn("test", self.backend.markers)

    def test_remote_sender_watch_survives_open_input_and_cancels_on_disconnect(self):
        source = ("import time; from queuekeeper import isolated_transport; "
                  "isolated_transport.watch_sender(); print('ready', flush=True); ")
        env = host_isolation.reduced(os.environ, PYTHONPATH=str(cli.TOOLKIT_ROOT / "src/python"))
        for suffix, disconnect in (("time.sleep(0.2)", False), ("time.sleep(10)", True)):
            with self.subTest(disconnect=disconnect), subprocess.Popen(
                    [sys.executable, "-c", source + suffix], env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                self.assertEqual(child.stdout.readline(), b"ready\n")
                if disconnect:
                    child.stdin.close()
                self.assertEqual(child.wait(timeout=5), -15 if disconnect else 0, child.stderr.read())

    def test_remote_wire_dispatch_uses_the_receiving_parent(self):
        self.project["vmPolicy"] = {"maxConcurrent": 1}
        (self.root / "queuekeeper.json").write_text(json.dumps(self.project))
        self.commit(self.root)
        mac = {**self.mac, 'ssh': 'synthetic'}
        sent = []

        def fake_ssh(command, *, data, keep_open, **options):
            self.assertTrue(keep_open)
            self.assertIn('StrictHostKeyChecking=yes', command)
            request = json.loads(data)
            sent.append(request['dispatch'])
            self.assertEqual(request['workload']['vmPolicy'], {"placement": "either", "maxConcurrent": 1})
            self.assertEqual(request['workload']['originParent'], self.mac['id'])
            with patch.object(isolated_wire, 'read_input', return_value=request), \
                    patch.object(isolated_transport, 'watch_sender'), contextlib.redirect_stdout(StringIO()) as output:
                isolated_transport.main(str(self.base))
            return subprocess.CompletedProcess(command, 0, output.getvalue().encode(), b'')

        with patch.object(isolated_wire, 'call', side_effect=fake_ssh):
            status = self.invoke('remote', 'run', '--host', 'synthetic', '--expect', '1', 'install', mac=mac)
        self.assertEqual(status, 0, self.backend.output)
        record = self.registry.attempt(sent[0])
        self.assertEqual(record['state'], 'released')
        self.assertTrue(record['absenceConfirmed'])
        self.assertEqual(record['parentId'], mac['id'])
        self.assertEqual(record['workload']['vmPolicy']['maxConcurrent'], 1)
        self.assertEqual(isolation_receipts.project_usage(self.root), 0)
        self.assertEqual(self.backend.events.count('dispose'), 1)

    def test_a_remote_refusal_says_why_and_an_older_receiver_gives_none(self):
        mac = {**self.mac, 'name': 'worker', 'ssh': 'synthetic'}
        for older in (False, True):
            def fake_ssh(command, *, data, **options):
                with patch.object(isolated_wire, 'read_input', return_value=json.loads(data)), \
                        patch.object(isolated_transport, 'watch_sender'), \
                        patch.object(execution, 'clean_tree', return_value=False), \
                        patch.object(isolated_transport, 'landed_copy', return_value=(None, 'it has none')), \
                        contextlib.redirect_stdout(StringIO()) as output:
                    isolated_transport.main(str(self.base))
                answer = json.loads(output.getvalue())
                if older: answer.pop('reason')
                return subprocess.CompletedProcess(command, 0, json.dumps(answer).encode(), b'')

            with self.subTest(older=older), patch.object(isolated_wire, 'call', side_effect=fake_ssh), \
                    contextlib.redirect_stderr(StringIO()) as said:
                self.assertEqual(self.invoke('remote', 'run', '--host', 'synthetic', 'install', mac=mac), 78)
            self.assertIn('worker refused the isolated run: ' + ('it gave no reason' if older else
                          'its shared Queuekeeper checkout is at another revision'), said.getvalue())
        self.assertEqual(self.backend.events, [])

    def test_an_uncommitted_project_is_refused_before_the_wait_for_a_busy_mac(self):
        (self.root / 'untracked').write_text('changed')
        busy = remote.EnvironmentPlacement([], [None], ['full'])
        with patch.object(remote, 'isolated_placement', return_value=busy), \
                patch.object(remote, 'wait_isolated', side_effect=AssertionError('waited')), \
                contextlib.redirect_stderr(StringIO()) as said:
            self.assertEqual(cli.main(['--project', str(self.root), 'run', '--here', 'install']), 78)
        self.assertIn('need a clean committed project tree', said.getvalue())

    def test_no_executor_and_queue_refuse_before_startup(self):
        with patch.object(execution, 'provider_for', return_value=None), patch.object(cli, 'load_plugins') as load:
            self.assertEqual(self.invoke('run', '--here', 'install'), 78)
            load.assert_not_called()
        with patch.object(remote, 'isolated_placement', return_value=self.place(self.mac)), \
                patch.object(execution, 'provider_for', return_value=None), self.assertRaises(isolation.Unavailable):
            merge_queue.check_landing(self.root, self.project, self.project, lambda: ['work.py'])
        plan = {'root': str(self.root), 'project': {'directory': self.root.name, 'repository': '.git',
                'commit': self.git(self.root, 'rev-parse', 'HEAD')}, 'work': ['run', '--here', 'install']}
        with self.assertRaises(host.Refusal): host.refuse_isolated_dispatch(plan)
        self.assertEqual(self.backend.events, [])
        self.assertFalse((self.root / 'seen').exists())

    def test_a_networked_lane_needs_its_own_approval_and_never_enters_the_queue(self):
        named = isolation.requirement('lane', {**REQUIREMENT, 'network': ['example.com:443']})
        with self.assertRaisesRegex(isolation.Unavailable, 'cannot run in the merge queue'):
            execution.check_queue(self.project, {'install': named})
        self.project['lanes']['install']['isolation'] = named._asdict()
        (self.root / 'queuekeeper.json').write_text(json.dumps(self.project))
        self.commit(self.root)
        workload = execution.package(self.root, execution.config.TOOLKIT_ROOT, self.project, 'install', named, [], None)
        def receive(): return execution.receive(self.root, self.mac, self.first, workload, os.urandom(16).hex())
        with self.assertRaisesRegex(isolation.Unavailable, 'cannot limit a VM'): receive()
        self.backend.allow_network = lambda grant: self.fail('nobody approved it')
        with self.assertRaisesRegex(isolation.Unavailable, 'no approval'): receive()
        self.assertEqual(self.backend.events, [], 'nothing was made')

    def test_queue_executes_the_whole_lane_and_keeps_parent_receipt(self):
        dispatch = 'a' * 32
        with patch.object(remote, 'isolated_placement', return_value=self.place(self.mac)),                 contextlib.redirect_stdout(StringIO()), host_isolation.unrecorded():
            self.assertEqual(merge_queue.check_landing(self.root, self.project, self.project, lambda: ['work.py']),
                             {'install': isolation.requirement('install', REQUIREMENT)})
            self.assertEqual(execution.queue_main(str(self.root), str(cli.TOOLKIT_ROOT), 'install',
                                                  'clean-vm:books-ui-v1', dispatch, '{}'), 0, self.backend.output)
        receipt = json.loads(isolation_receipts.path_of(self.root, dispatch).read_text())
        self.assertEqual(receipt['state'], 'released')
        self.assertEqual(receipt['cleanup'], 'confirmed')
        self.assertEqual(receipt['parentId'], self.mac['id'])
        self.assertEqual(receipt['profileRevision'], self.first['revision'])
        self.assertEqual(receipt['providerVersion'], 'fixture-v1')
        self.assertEqual(receipt['tests']['executed'], 1)
        self.assertFalse((self.root / 'seen').exists())
        self.assertEqual(self.backend.events.count('dispose'), 1)

    def test_mixed_queue_receipts_use_fresh_instances_and_never_touch_the_host(self):
        other_key = ("tart", "cli-v1")
        other = self.registry.find(self.registry.change("add", *other_key, DEFINITION), other_key)
        self.project["lanes"]["account"] = {**self.project["lanes"]["install"],
                                              "isolation": {"kind": "clean-vm", "profile": "cli-v1"}}
        self.project["lanes"]["gate"] = {"command": ["true"]}
        self.project["queue"]["lanes"] = ["gate", "account", "install"]
        (self.root / "queuekeeper.json").write_text(json.dumps(self.project))
        self.commit(self.root)

        def placement(lanes, name, **options):
            item = other if lanes[name]["isolation"]["profile"] == "cli-v1" else self.first
            return remote.EnvironmentPlacement([(0, 0, self.mac, item)], [], [])

        original = dict(self.backend.original)
        with patch.object(remote, "isolated_placement", side_effect=placement), \
                contextlib.redirect_stdout(StringIO()), host_isolation.unrecorded():
            required = merge_queue.check_landing(self.root, self.project, self.project, lambda: ["work.py"])
            self.assertEqual(set(required), {"account", "install"})
            records = []
            for name in ("account", "install", "account"):
                dispatch = str(len(records) + 1) * 32
                status = execution.queue_main(str(self.root), str(cli.TOOLKIT_ROOT), name,
                                              str(required[name]), dispatch, "{}")
                self.assertEqual(status, 0, self.backend.output)
                record = json.loads(isolation_receipts.path_of(self.root, dispatch).read_text())
                self.assertEqual(record["requested"], str(required[name]))
                self.assertEqual(record["actual"], record["requested"])
                self.assertEqual(record["cleanup"], "confirmed")
                self.assertEqual(record["state"], "released")
                self.assertEqual(record["parentId"], self.mac["id"])
                self.assertEqual(record["tests"]["executed"], 1)
                self.assertEqual(self.backend.markers.count("test"), 1)
                records.append(record)
        attempts = self.registry.read()["attempts"].values()
        self.assertEqual(len({attempt["identity"] for attempt in attempts}), 3)
        self.assertEqual(len({record["attempt"] for record in records}), 3)
        self.assertEqual(self.backend.events.count("create"), 3)
        self.assertEqual(self.backend.events.count("dispose"), 3)
        self.assertEqual(self.backend.original, original)
        self.assertFalse((self.root / "seen").exists())
        self.assertFalse((self.root / ".build").exists())

    def test_wrong_result_and_write_back_have_no_verdict_and_dispose(self):
        self.backend.wrong = True
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.backend.wrong, self.backend.write_back = False, True
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.assertEqual(self.backend.events.count('dispose'), 2)
        self.assertFalse((self.root / 'project-tracked').exists())

    def test_no_verdict_says_why_without_repeating_what_a_guest_or_path_said(self):
        for error, words in ((ValueError("the guest\nstopped"), "ValueError: the guest stopped"),
                             (TimeoutError("boot timed out"), "TimeoutError: boot timed out"),
                             (isolation.Unavailable("no VM"), "Unavailable: no VM"), (ValueError(), "ValueError"),
                             (FileNotFoundError(2, "missing", "/private/secret"), "FileNotFoundError"),
                             (json.JSONDecodeError("bad", "guest output", 0), "JSONDecodeError")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(execution.no_verdict_reason(error), words)
        said = StringIO()
        with patch.object(self.backend, 'run_workload', side_effect=ValueError("synthetic transport refusal")), \
                contextlib.redirect_stderr(said):
            self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.assertIn("ended without a verdict: ValueError: synthetic transport refusal", said.getvalue())

    def test_missing_receipt_has_no_verdict_even_after_disposal(self):
        self.backend.missing = True
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.assertEqual(self.backend.events.count('dispose'), 1)
        path, = (remote.store(self.root) / 'isolated-attempts').glob('*.json')
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt['cleanup'], 'confirmed')
        self.assertEqual(receipt['outcome'], 'no-verdict')

    def test_uncertain_teardown_prevents_a_duplicate_dispatch(self):
        self.backend.uncertain = True
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        self.assertEqual(self.backend.events.count('create'), 1)
        attempt, = self.registry.read()['attempts'].values()
        self.assertEqual(attempt['state'], 'quarantined')
        self.assertIsNone(attempt['result'])

    def test_assertion_failure_remains_a_judged_failure(self):
        script = self.root / 'work.py'
        script.write_text(script.read_text() + "\nif sys.argv[1] == 'test': raise AssertionError('synthetic failure')\n")
        self.commit(self.root)
        self.assertIn(self.invoke('run', '--here', 'install'), (1, 2))
        path, = (remote.store(self.root) / 'isolated-attempts').glob('*.json')
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt['outcome'], 'failed')
        self.assertEqual(receipt['cleanup'], 'confirmed')

    def test_killed_job_keeps_available_evidence_and_disposes(self):
        self.backend.interrupt = True
        self.assertEqual(self.invoke('run', '--here', 'install'), 3)
        ended = list(self.registry.read()['attempts'].values())[0]
        self.assertEqual(ended['state'], 'released')
        self.assertIsNone(ended['result'])
        self.assertEqual(ended['workload'], self.backend.workload.identity())
        self.assertTrue((Path(ended['evidence']['directory']) / 'run.log').exists())

    def test_recovery_can_use_the_journal_without_the_original_workload_object(self):
        workload = execution.package(self.root, cli.TOOLKIT_ROOT, self.project, 'install',
                                     isolation.requirement('install', REQUIREMENT), (), None)
        registry = host.EnvironmentRegistry(adapter=execution.ExecutionAdapter(self.backend, workload))
        claim = resources.EnvironmentClaim(registry, self.first, parent_id=registry.parent)
        with resources.Admission('synthetic death', environment=claim, timeout=0):
            attempt = claim.attempt
            attempt.prepare(60, workload=workload.identity())
            attempt.run(120)
            claim.token = None  # Simulate a supervisor that died before normal teardown.
        with patch.object(host, 'supervisor_alive', return_value=False):
            ended = environment_attempts.recover(host.EnvironmentRegistry(), attempt.record['id'])
        self.assertEqual(ended['state'], 'released')
        self.assertIsNone(ended['result'])
        self.assertTrue((Path(ended['evidence']['directory']) / 'run.log').exists())

    def test_run_retires_a_killed_runs_vm_that_keeps_the_mac_busy_and_then_runs(self):
        workload = execution.package(self.root, cli.TOOLKIT_ROOT, self.project, 'install',
                                     isolation.requirement('install', REQUIREMENT), (), None)
        registry = host.EnvironmentRegistry(adapter=execution.ExecutionAdapter(self.backend, workload))
        claim = resources.EnvironmentClaim(registry, self.first, parent_id=registry.parent)
        with resources.Admission('killed run', environment=claim, timeout=0):
            claim.attempt.prepare(60, workload=workload.identity())
            claim.attempt.run(120)
            claim.token = None  # Its supervisor was killed: nothing tears the VM down.
        dead, alive = claim.attempt.record, host.supervisor_alive
        busy = remote.EnvironmentPlacement([], [None], ["the physical Mac's VM limit is full"])

        def survey(*args, **options):
            free = host.EnvironmentRegistry().attempt(dead['id'])['state'] == 'released'
            return self.place(self.mac) if free else busy

        # Without the recovery the run would wait for its 90 minutes: one survey is all it gets.
        wait = lambda survey, timeout, **options: survey()
        with patch.object(remote, 'isolated_placement', side_effect=survey), \
                patch.object(remote, 'wait_isolated', side_effect=wait), \
                patch.object(remote.farm, 'read', return_value=[]), \
                patch.object(remote.farm, 'environment_parent', return_value=self.mac), \
                patch.object(host, 'supervisor_alive', side_effect=lambda owner: owner != dead['owner'] and alive(owner)), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as said, \
                host_isolation.unrecorded():
            self.assertEqual(cli.main(['--project', str(self.root), 'run', '--here', 'install']), 0, said.getvalue())
        self.assertIn(f"retired VM attempt {dead['id']}", said.getvalue())
        results = {item['id']: item['result'] for item in self.registry.read()['attempts'].values()}
        self.assertIsNone(results.pop(dead['id']))
        self.assertEqual(list(results.values()), [{'exitCode': 0}])

    def queued(self):
        """The queued requests of this test's own Mac."""
        try: return json.loads((self.here / resources.QUEUE).read_text())["waiters"]
        except FileNotFoundError: return []

    def await_queue(self, condition):
        deadline = time.monotonic() + host_isolation.stretched(30)
        while not condition(self.queued()):
            self.assertLess(time.monotonic(), deadline, self.queued())
            time.sleep(0.02)

    def waiting_run(self, surveys, *words):
        """(exit status, what it said) of a run whose surveys, one after another, are those given."""
        found = iter(surveys)
        def survey(*_arguments, **_options):
            made = next(found)
            return made() if callable(made) else made
        wait = remote.wait_isolated
        with self.real_processes(), patch.object(remote, 'isolated_placement', side_effect=survey), \
                patch.object(remote, 'wait_isolated', side_effect=lambda *a, **k: wait(*a, **{**k, 'poll': 0.01})), \
                patch.object(remote.farm, 'read', return_value=[]), \
                patch.object(remote.farm, 'environment_parent', return_value=self.mac), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as said, \
                host_isolation.unrecorded():
            return cli.main(['--project', str(self.root), 'run', '--here', *words, 'install']), said.getvalue()

    def test_a_waiting_run_holds_its_place_before_later_whole_mac_work_until_it_is_admitted(self):
        """vocaro/queuekeeper#736."""
        busy = remote.EnvironmentPlacement([], [None], ['a whole-host lane runs'], places={None: {'width': 2}})
        later = []

        def held():
            self.await_queue(lambda waiters: len(waiters) == 1)
            [place] = self.queued()
            self.assertEqual((place['wholeHost'], place['width'], place['heldFor']), (True, 2, host.mac_name()))
            # Later work that needs the whole Mac waits behind it, and one-slot work still starts beside it.
            # This runs inside the waiting run, so they state an arrival of their own.
            with resources.request_order(time.time(), None):
                with self.assertRaisesRegex(TimeoutError, 'behind a whole-host lane queued ahead of it: install'):
                    with resources.Admission('later gate', whole_host=True, timeout=0): self.fail('admitted')
                with resources.Admission('small', timeout=0): later.append('beside')
            return busy

        def ready():
            later.append(self.queued()[0]['identity'])
            return self.place(self.mac)

        created = self.backend.create
        def create(attempt, **options):
            later.append([waiter['identity'] for waiter in self.queued()])
            return created(attempt, **options)
        with patch.object(self.backend, 'create', side_effect=create):
            status, said = self.waiting_run([busy, busy, held, ready])
        self.assertEqual(status, 0, said)
        self.assertIn("install holds a place in this Mac's queue while it waits", said)
        self.assertEqual(later[0], 'beside')
        self.assertRegex(later[1], '^[0-9a-f]{32}$')
        self.assertEqual(later[2], [], 'the place outlived the admission it was held for')
        self.assertEqual(self.queued(), [])

    def test_a_waiting_run_gives_up_its_place_when_the_vm_is_full_and_however_it_ends(self):
        busy = remote.EnvironmentPlacement([], [None], ['a whole-host lane runs'], places={None: {'ordinary': True}})
        full = remote.EnvironmentPlacement([], [None], ["the physical Mac's VM limit is full"])
        def held():
            self.await_queue(lambda waiters: [waiter.get('ordinary') for waiter in waiters] == [True])
            return full
        def given_up():
            self.await_queue(lambda waiters: not waiters)
            return busy
        def failed():
            self.await_queue(bool)
            raise OSError('the farm file cannot be read')
        status, said = self.waiting_run([busy, busy, held, given_up, busy, failed])
        self.assertEqual(status, 78, said)
        self.assertIn('the farm file cannot be read', said)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.backend.events, [])

    def test_a_run_inside_another_admission_is_refused_before_it_waits_for_its_callers_slots(self):
        busy = remote.EnvironmentPlacement([], [None], ['full'], places={None: {'width': 2}})
        with resources.Admission('the caller', timeout=0):
            status, said = self.waiting_run([busy])
        self.assertEqual(status, 78)
        self.assertIn('cannot cover the requested run options or nesting', said)
        self.assertEqual(self.queued(), [])

    def test_a_dispatch_carries_the_runs_arrival_and_place_to_the_receiver(self):
        mac, place, seen = {'name': 'worker', 'ssh': 'synthetic', 'id': self.registry.parent}, 'd' * 32, {}
        receiving = self.base / 'receiving'
        receiving.mkdir()

        def receive(root, *_arguments, **_options):
            seen.update(age=time.time() - resources.request_started(), place=resources.request_place())
            raise isolation.Unavailable('seen')

        def fake_ssh(command, **options):
            request = json.loads(options['data'])
            request.update(changes)
            with patch.object(isolated_wire, 'read_input', return_value=request), \
                    patch.object(isolated_transport, 'watch_sender'), patch.object(execution, 'receive', side_effect=receive), \
                    contextlib.redirect_stdout(StringIO()) as output, resources.request_order(time.time(), None):
                isolated_transport.main(str(receiving))
            return subprocess.CompletedProcess(command, 0, output.getvalue().encode(), b'')

        workload = execution.package(self.root, cli.TOOLKIT_ROOT, self.project, 'install',
                                     isolation.requirement('install', REQUIREMENT), (), None)
        for changes, reason in (({}, 'seen'), ({'place': 'other'}, 'no valid arrival or place'),
                                ({'requestAge': -1}, 'no valid arrival or place')):
            with self.subTest(changes), patch.object(isolated_wire, 'call', side_effect=fake_ssh), \
                    resources.request_order(time.time() - 600, place), self.assertRaisesRegex(isolation.Unavailable, reason):
                isolated_transport.send(self.root, mac, self.first, workload, 'e' * 32)
        self.assertEqual(seen['place'], place)
        self.assertAlmostEqual(seen['age'], 600, delta=60)

    def landed_toolkit(self):
        """(a Queuekeeper checkout whose receiver only reports what it is given, its commits: one that landed, one that
        landed after it and is checked out, and one that never landed)."""
        kit, package = self.base / 'queuekeeper', self.base / 'queuekeeper/src/python/queuekeeper'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / 'checkout.py').write_text('def activate(root): pass\n')
        (package / 'isolated_transport.py').write_text('''import json, os, sys
from pathlib import Path
def main(base):
    data = sys.stdin.buffer.read(int.from_bytes(sys.stdin.buffer.read(8), "big"))
    print(json.dumps({"ran": __file__, "base": base, "request": json.loads(data)}), flush=True)
    if json.loads(data).get("wait"):
        os.read(0, 1)
        Path(base, "canceled").touch()
    raise SystemExit(json.loads(data).get("exit"))
''')
        commits = []
        for word in ('landed', 'later', 'never landed'):
            (kit / 'word').write_text(word)
            if not commits: toolkit.commit(kit)
            else: self.commit(kit)
            commits.append(self.git(kit, 'rev-parse', 'HEAD'))
        self.git(kit, 'checkout', '-q', commits[1])
        self.git(kit, 'update-ref', 'refs/remotes/origin/main', commits[1])
        self.enterContext(patch.object(execution.config, 'TOOLKIT_ROOT', kit))
        self.enterContext(patch.dict(os.environ, {host.PINS_DIRECTORY: str(self.base / 'pins')}))
        return kit, commits

    def test_a_receiver_that_moved_on_runs_only_a_landed_commit_from_its_own_copy(self):
        """vocaro/queuekeeper#752."""
        kit, (landed, _later, never) = self.landed_toolkit()
        copy, why = isolated_transport.landed_copy(landed)
        self.assertIsNone(why)
        self.assertTrue(execution.clean_tree(copy, landed))
        self.assertEqual((copy / 'word').read_text(), 'landed')
        self.assertEqual((kit / 'word').read_text(), 'later', 'the shared checkout was moved')
        for commit, reason in ((never, 'knows no landed commit'), ('0' * 40, 'knows no landed commit'),
                               ('--all', 'names no commit'), ('origin/main', 'names no commit')):
            with self.subTest(commit): self.assertRegex(str(isolated_transport.landed_copy(commit)), f'None, .*{reason}')
        self.assertIn('its origin could not be read', isolated_transport.landed_copy(never)[1])
        # A commit that landed since this Mac last looked is fetched. One that its origin holds elsewhere is not run.
        origin = self.base / 'origin'
        self.git(self.base, 'clone', '-q', '--no-local', str(kit), str(origin))
        self.git(origin, 'checkout', '-q', '-B', 'main')
        (origin / 'word').write_text('newer')
        self.commit(origin)
        newer = self.git(origin, 'rev-parse', 'HEAD')
        self.git(origin, 'checkout', '-q', '-b', 'proposed')
        (origin / 'word').write_text('proposed')
        self.commit(origin)
        self.git(kit, 'remote', 'add', 'origin', str(origin))
        copy_of_newer, why = isolated_transport.landed_copy(newer)
        self.assertIsNone(why)
        self.assertEqual((copy_of_newer / 'word').read_text(), 'newer')
        self.assertEqual((kit / 'word').read_text(), 'later', 'the fetch moved the shared checkout')
        self.assertRegex(isolated_transport.landed_copy(self.git(origin, 'rev-parse', 'proposed'))[1],
                         '^this Mac knows no landed commit [0-9a-f]{12}$')
        # A copy never hands over to another, so a run cannot go round.
        with patch.object(execution.config, 'TOOLKIT_ROOT', copy):
            self.assertIsNone(isolated_transport.landed_copy(landed)[0])

    def test_a_request_from_an_earlier_landed_commit_is_answered_by_that_copy(self):
        kit, (landed, later, _never) = self.landed_toolkit()
        workload = SimpleNamespace(toolkit=SimpleNamespace(commit=landed))
        request = {'version': isolated_transport.VERSION, 'parentId': host.hardware_id(), 'dispatch': 'e' * 32,
                   'project': 'absent', 'ifFree': False, 'workload': {}, 'registration': {}}
        handed = []
        def receive():
            with patch.object(isolated_wire, 'read_input', return_value=request), \
                    patch.object(isolated_wire, 'decode', return_value=workload), \
                    patch.object(isolated_transport, 'watch_sender'), \
                    patch.object(isolated_transport, 'hand_over', side_effect=lambda *given: handed.append(given)), \
                    patch.object(execution, 'receive', return_value=('here', {})), \
                    contextlib.redirect_stdout(StringIO()) as output:
                isolated_transport.main(str(self.base))
            return output.getvalue()
        self.assertEqual(receive(), '', 'both receivers answered')
        self.assertEqual(handed, [(host.pin_path(kit.name, landed), str(self.base), request)])
        workload.toolkit.commit = later
        self.assertEqual(json.loads(receive())['attempt'], 'here')
        self.assertEqual(len(handed), 1)

    def test_a_handed_over_request_is_answered_there_and_canceled_when_the_sender_is_lost(self):
        _kit, (landed, *_rest) = self.landed_toolkit()
        copy, _why = isolated_transport.landed_copy(landed)
        source = ('import sys; from queuekeeper import isolated_transport as transport, isolated_wire; '
                  'request = isolated_wire.read_input(); transport.watch_sender(); '
                  'transport.hand_over(sys.argv[1], sys.argv[2], request)')
        env = host_isolation.reduced(os.environ, PYTHONPATH=str(cli.TOOLKIT_ROOT / 'src/python'))
        for request, status in (({'word': 'x' * 200_000}, 0), ({'exit': 3}, 3), ({'wait': True}, -15)):
            data = isolated_wire.pack(request)
            with self.subTest(status), subprocess.Popen(
                    [sys.executable, '-c', source, str(copy), str(self.base)], env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                child.stdin.write(len(data).to_bytes(8, 'big') + data)
                child.stdin.flush()
                answer = json.loads(child.stdout.readline())
                self.assertEqual(answer['request'], request)
                self.assertTrue(Path(answer['ran']).is_relative_to(copy), answer['ran'])
                if status == -15: child.stdin.close()
                self.assertEqual(child.wait(timeout=host_isolation.stretched(20)), status, child.stderr.read())
        deadline = time.monotonic() + host_isolation.stretched(20)
        while not (self.base / 'canceled').exists():
            self.assertLess(time.monotonic(), deadline, 'the copy never learned that the sender was lost')
            time.sleep(0.02)

    def test_a_waiting_run_keeps_its_place_while_a_mac_answers_late_but_not_for_long(self):
        """vocaro/queuekeeper#736."""
        busy = remote.EnvironmentPlacement([], [None], ['a whole-host lane runs'], places={None: {'width': 2}})
        late = remote.EnvironmentPlacement([], [None], ['it did not answer in 10s'], unread=[None])
        kept = []
        def held():
            self.await_queue(bool)
            kept.append(self.queued()[0]['pid'])
            return late
        def still():
            kept.extend(waiter['pid'] for waiter in self.queued())
            return late
        def lapse():
            clock.append(remote.resources.PLACE_SECONDS + 1)
            return late
        def given_up():
            self.await_queue(lambda waiters: not waiters)
            raise OSError('the end of this test')
        clock, monotonic = [0], time.monotonic
        with patch.object(remote.time, 'monotonic', side_effect=lambda: monotonic() + clock[-1]):
            status, said = self.waiting_run([late, busy, busy, held, late, still, lapse, given_up])
        self.assertEqual(status, 78, said)
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0], kept[1], 'the place was given up and taken again')
        self.assertEqual(said.count('gives up its place'), 1, said)
        self.assertIn("since that Mac's capacity could not be read for a while", said)

    def test_busy_provider_is_a_busy_result_and_never_allocates(self):
        found = remote.EnvironmentPlacement([], [None], ['full'])
        with patch.object(remote, 'isolated_placement', return_value=found):
            self.assertEqual(cli.main(['--project', str(self.root), 'run', '--here', '--if-free', 'install']), 75)
        self.assertEqual(self.backend.events, [])

    def test_a_toolkit_with_uncommitted_changes_is_refused_before_anything_starts(self):
        kit = self.base / 'toolkit'
        kit.mkdir()
        (kit / 'tracked').write_text('committed')
        toolkit.commit(kit)
        request = isolation.requirement('install', REQUIREMENT)
        # Without a change this checkout is accepted, so only the change can be what is refused below.
        self.assertTrue(execution.package(self.root, kit, self.project, 'install', request, (), None))
        for name in ('tracked', 'untracked'):
            with self.subTest(name):
                (kit / name).write_text('changed')
                said = StringIO()
                with patch.object(cli, 'TOOLKIT_ROOT', kit), contextlib.redirect_stderr(said):
                    self.assertEqual(self.invoke('run', '--here', 'install'), 78)
                self.assertIn('isolated runs need a clean trusted Queuekeeper checkout', said.getvalue())
                self.git(kit, 'checkout', '-q', '--', 'tracked')
        self.assertEqual(self.backend.events, [])

    def test_unrepresentable_tree_and_export_link_are_refused(self):
        (self.root / 'work.py').write_text('changed')
        self.assertEqual(self.invoke('run', '--here', 'install'), 78)
        self.assertEqual(self.backend.events, [])
        output = self.base / 'output'
        output.mkdir()
        (output / 'run.log').symlink_to(self.root / 'work.py')
        with self.assertRaises(isolation.Invalid): execution.collect_files(output)
