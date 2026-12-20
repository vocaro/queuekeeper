"""No real accounts, helpers, privilege transitions, or sockets are needed by these tests."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from types import SimpleNamespace
import uuid
from unittest.mock import Mock, patch

import host_isolation
from queuekeeper import __version__, environment_attempts, environment_doctor, isolated_execution as execution, isolation, resources
from queuekeeper.processes import Unconfirmed
from queuekeeper_mac_desktop import clean_users as users, clean_user_service as service, clean_user_guest as guest, clean_user_mac as native
from test_support.environments import AdmissionMac, CONTRACT


GENERATION = 'a' * 32
POOL = {'generation': GENERATION, 'enabled': True, 'capacity': 2, 'contract': CONTRACT}


class Driver:
    def __init__(self):
        self.accounts = {}
        self.counter = 700
        self.interrupted = False
        self.survivor = False
        self.retired = []

    def provision(self, record):
        name = record['accountName']
        if name in self.accounts: raise AssertionError('duplicate create')
        self.counter += 1
        uid = self.counter + os.getuid()
        self.accounts[name] = dict(name=name, uid=uid, gid=20, groups=[20], directoryGroups=[12, 20, 61], generation=GENERATION,
            uuid=str(uuid.uuid4()), home=str(users.HOMES / name), homeDevice=1, homeInode=uid,
            homeOwner=uid, admin=False, secureToken=False, volumeOwner=False, protected=False, loggedIn=False,
            homeSafe=True, uniqueUID=True, localAccount=True, processCount=0, unused=True)
        if self.interrupted: raise RuntimeError('interrupted create')

    def observe(self, record):
        account = self.accounts.get(record['accountName'])
        return {'fenced': True, 'marker': record['marker'], 'account': dict(account)} if account else {
            'fenced': True, 'absent': True, 'absenceVerified': True}

    def qualify(self, pool):
        record = {'accountName': 'qkuser_' + 'f' * 24}
        self.provision(record)
        account = self.accounts.pop(record['accountName'])
        return {'generation': GENERATION, 'contract': CONTRACT, 'account': account, 'retired': True}

    def run(self, record, workload, *, emit, timeout, canceled):
        account = self.accounts[record['accountName']]
        account['unused'] = False
        account['processCount'] = int(self.survivor)
        return {'exitCode': 0, 'executionUID': account['uid'], 'executionGID': 20, 'executionGroups': [20],
                'privateContext': True, 'credentialsAbsent': True, 'workload': workload['identity']}

    def quiesce(self, record):
        if not self.survivor: self.accounts[record['accountName']]['processCount'] = 0

    def collect(self, record): return {'files': {}}

    def retire(self, record):
        self.retired.append(record['accountName'])
        self.accounts.pop(record['accountName'])


class Client:
    def __init__(self, lifecycle): self.lifecycle = lifecycle
    def request(self, operation, fields, *, timeout, **options):
        return self.lifecycle.request(os.getuid(), operation, fields, emit=options.get('emit'))


class CleanUsers(AdmissionMac):
    def setUp(self):
        super().setUp()
        self.driver = Driver()
        self.private = self.base / 'service'
        self.private.mkdir()
        self.auth = service.Authority(os.getuid(), self.registry.parent, self.registry.path, {'private-pool': POOL})
        self.lifecycle = service.Lifecycle(self.private, self.auth, self.driver)
        self.backend = self.registry.adapter = users.Provider(Client(self.lifecycle))
        found = self.registry.change('add', 'users', 'cli-v1', {
            'source': 'private-pool', 'ownership': 'managed', 'capacity': 2, 'contract': CONTRACT})
        self.item = self.registry.find(found, ('users', 'cli-v1'))

    def test_read_only_service_health_version_and_drain(self):
        self.lifecycle.version = __version__
        self.assertEqual(self.backend.health()['state'], 'available')
        self.lifecycle.version = '0.0.0'
        self.assertEqual(self.backend.health()['state'], 'version-mismatch')
        with self.assertRaisesRegex(isolation.Unavailable, 'version mismatch'):
            self.backend.inspect('users', 'private-pool')
        self.lifecycle.version = __version__
        self.auth.draining = lambda: True
        self.assertEqual(self.backend.health()['state'], 'draining')
        ok, reason, attempts = environment_doctor.repair(self.registry, self.item)
        self.assertTrue(ok)
        self.assertIn('service remains drained', reason)
        self.assertEqual(attempts, [])
        self.assertFalse(self.driver.accounts)
        with self.assertRaisesRegex(ValueError, 'unauthorized'):
            self.lifecycle.request(os.getuid() + 1, 'health', {})

    def attempts(self):
        return [self.claim(self.item), self.claim(self.item)]

    def test_two_claims_use_distinct_identities_and_retire(self):
        # The service sees independently journaled leases under ordinary host admission.
        first, second = self.attempts()
        for claim in (first, second):
            with resources.Admission('synthetic detached supervisor', environment=claim, timeout=0):
                claim.token = None
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda claim: claim.attempt.prepare(10), [first, second]))
        self.assertEqual(len(self.driver.accounts), 2)
        self.assertNotEqual(first.attempt.record['identity'], second.attempt.record['identity'])
        self.assertEqual(len({a['uid'] for a in self.driver.accounts.values()}), 2)
        with self.assertRaises(ValueError): self.backend.create(first.attempt.record, timeout=10)
        for claim in (first, second):
            claim.attempt.dispose(10, abandoned=True)
            claim.confirm_end()
        self.assertFalse(self.driver.accounts)
        self.assertEqual(len(set(self.driver.retired)), 2)

    def test_interrupted_create_is_recovered_without_reuse(self):
        claim = self.claim(self.item)
        with resources.Admission('interrupted', environment=claim):
            self.driver.interrupted = True
            with self.assertRaises(RuntimeError): claim.attempt.prepare(10)
            self.assertEqual(claim.attempt.record['state'], 'quarantined')
            # A restarted service retrieves the exact private assignment from SQLite.
            self.lifecycle = service.Lifecycle(self.private, self.auth, self.driver)
            self.registry.adapter = users.Provider(Client(self.lifecycle))
            claim.attempt.record = environment_attempts.recover(self.registry, claim.attempt.record['id'], timeout=10)
            claim.confirm_end()
        self.assertFalse(self.driver.accounts)
        self.assertEqual(claim.attempt.record['state'], 'released')
        self.assertIsNone(claim.attempt.record['result'])

    def test_changed_guard_or_surviving_process_prevents_retirement(self):
        claim = self.claim(self.item)
        with resources.Admission('changed', environment=claim):
            claim.attempt.prepare(10)
            account = next(iter(self.driver.accounts.values()))
            account['admin'] = True
            with self.assertRaises(Unconfirmed):
                claim.attempt.dispose(10, abandoned=True)
            self.assertEqual(claim.attempt.record['state'], 'quarantined')
            self.assertFalse(self.driver.retired)
            account['admin'] = False
            account['processCount'] = 1
            self.driver.survivor = True
            with self.assertRaises(Unconfirmed):
                environment_attempts.recover(self.registry, claim.attempt.record['id'], timeout=10)
            self.assertFalse(self.driver.retired)
            self.driver.survivor = False
            claim.attempt.record = environment_attempts.recover(self.registry, claim.attempt.record['id'], timeout=10)
            claim.confirm_end()
        self.assertFalse(self.driver.accounts)

    def test_untrusted_peer_and_invalid_identity(self):
        self.assertRaises(ValueError, self.auth, os.getuid() + 1, 'inspect', {'pool': 'private-pool'})
        claim = self.claim(self.item)
        with resources.Admission('identity', environment=claim):
            claim.attempt.prepare(10)
            account = next(iter(self.driver.accounts.values()))
            original = dict(account)
            for field, value in [('uuid', 'invalid'), ('homeSafe', False), ('secureToken', True),
                                 ('volumeOwner', True), ('protected', True), ('loggedIn', True),
                                 ('uniqueUID', False), ('homeOwner', 0), ('groups', [20, 80]),
                                 ('home', '/Users/owner')]:
                with self.subTest(field=field):
                    account[field] = value
                    with self.assertRaises(ValueError): self.backend.observe(claim.attempt.record, timeout=10)
                    account.update(original)
            claim.attempt.dispose(10, abandoned=True)
            claim.confirm_end()

    def test_run_consumes_identity_and_checks_actual_uid(self):
        tree = execution.Tree('a' * 40, b'')
        workload = execution.Workload(tree, tree, (), 'install', isolation.Requirement('clean-user', 'cli-v1'), (), None)
        package = users.packed(workload)
        self.assertEqual(guest.unpack(package), workload)
        package['identity']['project'] = 'b' * 40
        with self.assertRaises(ValueError): guest.unpack(package)
        claim = self.claim(self.item)
        with resources.Admission('workload', environment=claim):
            claim.attempt.prepare(10, workload=workload.identity())
            claim.attempt.advance('running', 'synthetic command intent')
            record = claim.attempt.record
            result = self.backend.run_workload(record, workload, timeout=10, canceled=lambda: None, emit=lambda event: None)
            self.assertEqual(result, {'exitCode': 0})
            with self.assertRaises(ValueError):
                self.backend.run_workload(record, workload, timeout=10, canceled=lambda: None, emit=lambda event: None)
            claim.attempt.dispose(10, abandoned=True)
            claim.confirm_end()
        claim = self.claim(self.item)
        with resources.Admission('wrong uid', environment=claim):
            claim.attempt.prepare(10, workload=workload.identity())
            claim.attempt.advance('running', 'synthetic command intent')
            original = self.driver.run
            with patch.object(self.driver, 'run', side_effect=lambda *args, **kwargs: {
                    **original(*args, **kwargs), 'executionUID': os.getuid()}):
                with self.assertRaises(ValueError):
                    self.backend.run_workload(claim.attempt.record, workload, timeout=10,
                                              canceled=lambda: None, emit=lambda event: None)
            claim.attempt.dispose(10, abandoned=True)
            claim.confirm_end()

    def test_cancelled_workload_with_survivor_cannot_release_admission(self):
        tree = execution.Tree('a' * 40, b'')
        workload = execution.Workload(tree, tree, (), 'install', isolation.Requirement('clean-user', 'cli-v1'), (), None)
        self.registry.adapter = execution.ExecutionAdapter(self.backend, workload)
        claim = self.claim(self.item)
        with resources.Admission('cancelled', environment=claim):
            claim.attempt.prepare(10, workload=workload.identity())
            original = self.driver.run
            self.driver.survivor = True
            def canceled(*args, **kwargs):
                original(*args, **kwargs)
                raise InterruptedError('synthetic client disconnected')
            with patch.object(self.driver, 'run', side_effect=canceled):
                with self.assertRaises(InterruptedError): claim.attempt.run(10)
            self.assertEqual(claim.attempt.record['state'], 'quarantined')
            self.assertEqual(len(self.driver.accounts), 1)
            with self.assertRaises(Unconfirmed):
                environment_attempts.recover(self.registry, claim.attempt.record['id'], timeout=10)
            self.assertFalse(self.driver.retired)
            self.driver.survivor = False
            claim.attempt.record = environment_attempts.recover(self.registry, claim.attempt.record['id'], timeout=10)
            claim.confirm_end()
        self.assertFalse(self.driver.accounts)
        self.assertIsNone(claim.attempt.record['result'])

    def test_stale_lease_revision_cannot_retire_and_missing_service_is_unavailable(self):
        claim = self.claim(self.item)
        with resources.Admission('revision', environment=claim):
            claim.attempt.prepare(10)
            stale = dict(claim.attempt.record)
            claim.attempt.advance('collecting', 'synthetic collection')
            with self.assertRaises(ValueError): self.backend.observe(stale, timeout=10)
            self.assertEqual(len(self.driver.accounts), 1)
            claim.attempt.dispose(10, abandoned=True)
            claim.confirm_end()
        with patch.object(self.backend.service, 'request', side_effect=OSError('no helper')):
            with self.assertRaises(isolation.Unavailable): self.backend.inspect('users', 'private-pool')

    def test_guest_checks_real_and_effective_identity_before_staging(self):
        account = dict(name='qkuser_' + 'a' * 24, uid=45001, gid=20, groups=[20],
                       home=str(self.base), homeDevice=1, homeInode=2)
        identity = SimpleNamespace(pw_name=account['name'], pw_dir=account['home'])
        info = SimpleNamespace(st_uid=45001, st_mode=0o40700, st_dev=1, st_ino=2)
        with patch.multiple(guest.os, getuid=lambda: 45001, geteuid=lambda: 45001,
                            getgid=lambda: 20, getegid=lambda: 20, getgroups=lambda: [20]), \
                patch.object(guest.pwd, 'getpwuid', return_value=identity), patch.object(Path, 'lstat', return_value=info):
            self.assertEqual(guest.verify_process(account), self.base)
            with patch.object(guest.os, 'geteuid', return_value=0):
                with self.assertRaises(ValueError): guest.verify_process(account)
            with patch.object(guest.os, 'getgroups', return_value=[20, 80]):
                with self.assertRaises(ValueError): guest.verify_process(account)

    def test_untrusted_socket_peer_cannot_even_supply_request_data(self):
        connection = Mock()
        with patch.object(users, 'peer_uid', return_value=os.getuid() + 1):
            service.serve_connection(connection, self.lifecycle)
        connection.makefile.assert_not_called()
        connection.sendall.assert_called_once()

    def test_native_home_guard_never_follows_replacement_link(self):
        driver = object.__new__(native.MacDriver)
        home = self.base / 'qkuser_synthetic'
        home.mkdir(mode=0o700)
        info = home.stat()
        account = {'uid': os.getuid(), 'name': home.name, 'homeDevice': info.st_dev, 'homeInode': info.st_ino}
        with patch.object(native, 'HOMES', self.base):
            self.assertEqual(driver.private_home(account), home)
            with patch.object(native.os.path, 'ismount', return_value=True):
                with self.assertRaises(ValueError): driver.private_home(account)
            home.rmdir()
            home.symlink_to(self.private)
            with self.assertRaises(ValueError): driver.private_home(account)
            self.assertTrue(self.private.exists())

    def test_default_never_reaches_service_in_private_namespace(self):
        with patch.object(users, 'trusted_socket', side_effect=AssertionError):
            self.assertIsNone(users.available())
