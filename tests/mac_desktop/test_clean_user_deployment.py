"""The package and approval path uses only private synthetic files and system doubles."""
import json
import errno
from contextlib import closing, redirect_stdout
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
import zipfile

import host_isolation
from queuekeeper import farm, isolated_execution
from queuekeeper_mac_desktop import clean_user_deployment as deployment
from queuekeeper_mac_desktop.clean_user_service import Authority


class Deployment(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.checkout = self.root / 'checkout'
        self.runtime = self.root / 'runtime'
        for name in ('src/python/queuekeeper/__init__.py',
                     'plugins/mac-desktop/src/queuekeeper_mac_desktop/clean_user_service.py', 'pyproject.toml'):
            file = self.checkout / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('[project]\nversion="2.0.0"\n' if name == 'pyproject.toml' else '# synthetic\n')
        python = self.runtime / 'bin/python3'
        python.parent.mkdir(parents=True)
        host_isolation.executable(python, '#!/bin/sh\nexit 0\n')
        self.archive = self.root / 'stage.zip'
        deployment.stage(self.checkout, self.runtime, self.archive)
        self.signature = self.root / 'signature'
        self.signature.write_bytes(b'synthetic signature')
        self.key = self.root / 'key'
        self.key.write_bytes(b'synthetic public key')
        self.pin = deployment.digest(self.key.read_bytes())
        self.policy = {'parentId': 'synthetic-parent', 'supervisorUID': 501, 'supervisorGroup': 20,
                       'registry': str(self.root / 'environments.json'), 'toolkit': str(deployment.TOOLKIT),
                       'uidMin': 60000, 'uidMax': 60999, 'pools': {'cli-tests': {
                           'enabled': True, 'capacity': 1, 'generation': 'a' * 32,
                           'contract': {'version': 1, 'runnerProtocol': 1, 'os': 'macos-26.2',
                                        'toolchain': 'python-3.14.2', 'network': 'none', 'gui': False}}}}

    def review(self, verify=Mock()):
        return deployment.review(self.archive, self.signature, self.key, self.pin,
                                 json.dumps(self.policy).encode(), parent='synthetic-parent', verify=verify)

    def test_reproducible_stage_and_fixed_service_entry(self):
        other = self.root / 'other.zip'
        deployment.stage(self.checkout, self.runtime, other)
        self.assertEqual(self.archive.read_bytes(), other.read_bytes())
        target = self.root / 'unpacked'
        target.mkdir()
        manifest = deployment.unpack(self.archive, target)
        self.assertEqual((target / 'service.py').read_text(), deployment.BOOTSTRAP)
        self.assertEqual((target / 'service.plist').read_bytes(), deployment.service_definition())
        self.assertEqual(manifest['runtime/bin/python3']['mode'], 0o755)
        plan = self.review()
        self.assertEqual(plan['version'], '2.0.0')
        self.assertEqual(plan['service']['ProgramArguments'], [str(deployment.PYTHON), '-I', '-S', '-B', str(deployment.ENTRY)])
        self.assertEqual(plan['service']['UserName'], 'root')

    def test_signer_and_policy_are_bound_to_approval(self):
        verify = Mock()
        first = self.review(verify)
        verify.assert_called_once_with('/usr/bin/openssl', 'dgst', '-sha256', '-verify', str(self.key),
                                       '-signature', str(self.signature), str(self.archive))
        self.policy['pools']['cli-tests']['capacity'] = 2
        self.assertNotEqual(first['planId'], self.review()['planId'])
        self.signature.write_bytes(b'other signed artifact')
        self.assertNotEqual(first['planId'], self.review()['planId'])
        self.key.write_bytes(b'untrusted key')
        with self.assertRaisesRegex(ValueError, 'fingerprint'):
            self.review()
        self.key.write_bytes(b'synthetic public key')
        with self.assertRaises(RuntimeError):
            self.review(Mock(side_effect=RuntimeError('signature verification refused')))

    def test_invalid_policy_and_unknown_host(self):
        self.policy['uidMin'] = 501
        with self.assertRaisesRegex(ValueError, 'UID range'):
            self.review()
        self.policy['uidMin'] = 60000
        self.policy['parentId'] = 'other-parent'
        with self.assertRaisesRegex(ValueError, 'physical parent'):
            self.review()

    def test_a_new_installation_is_refused_where_accounts_cannot_be_deleted(self):
        policy = ['tool', 'policy', '--supervisor-uid', '501', '--supervisor-group', '20', '--registry', '/registry.json',
                  '--uid-min', '60000', '--uid-max', '60999', '--pool', 'cli-tests', '--os', 'macos-26.2',
                  '--toolchain', 'python-3.14.2']
        files = ['a.zip', 'a.sig', 'a.pem', 'a.json', '--signer-sha256', 'a']
        for version, refused in (('26.5.1', False), ('27.0', True), ('27.3', True), ('28.1', True)):
            with self.subTest(version=version), patch.object(deployment, 'system', return_value=version.encode() + b'\n'):
                if not refused:
                    deployment.require_removable_accounts()
                    continue
                for words in (policy, ['tool', 'plan', *files], ['tool', 'apply', *files, '--approve', 'a']):
                    with patch('sys.argv', words), self.assertRaisesRegex(ValueError, 'not supported on macOS ' + version):
                        deployment.main()
        # A service installed before an upgrade to macOS 27 can still be drained and removed.
        with patch.object(deployment, 'system', return_value=b'27.3\n'), patch('sys.argv', ['tool', 'drain']), \
                patch.object(deployment, 'lifecycle_plan', return_value={'planId': 'a'}), redirect_stdout(io.StringIO()):
            deployment.main()

    def test_farm_setup_without_helper_reports_pending_approval(self):
        with patch.object(isolated_execution, 'provider_for', return_value=None), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(farm.main(['users', 'setup', '--host', 'here', '--json']), 78)
        self.assertEqual(json.loads(out.getvalue())['state'], 'pending-approval')

    def test_archive_never_extracts_path_traversal_or_links(self):
        with zipfile.ZipFile(self.archive, 'a') as archive:
            archive.writestr('../outside', 'not a permitted file')
        with self.assertRaisesRegex(ValueError, 'unexpected package'):
            deployment.unpack(self.archive)
        link = self.runtime / 'untrusted'
        link.symlink_to(self.key)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            deployment.stage(self.checkout, self.runtime, self.root / 'invalid.zip')

    def test_drain_disables_new_claims_without_changing_policy(self):
        pools = self.policy['pools']
        auth = Authority(501, 'synthetic-parent', self.policy['registry'], pools, draining=lambda: True)
        self.assertFalse(auth(501, 'inspect', {'pool': 'cli-tests'})['enabled'])
        self.assertTrue(pools['cli-tests']['enabled'])
        with self.assertRaisesRegex(ValueError, 'draining'):
            auth(501, 'claim', {'source': 'cli-tests'})
        with self.assertRaisesRegex(ValueError, 'unauthorized'):
            auth(502, 'inspect', {'pool': 'cli-tests'})

    def test_unretired_assignment_and_native_qualification_block_removal(self):
        state = self.root / 'state'
        for name in ('ledger', 'homes', 'native'):
            (state / name).mkdir(parents=True)
        with closing(sqlite3.connect(state / 'ledger/assignments.sqlite')) as db, db:
            db.execute('CREATE TABLE qualifications (generation TEXT)')
            db.execute('CREATE TABLE assignments (data TEXT)')
            db.execute('INSERT INTO assignments VALUES (?)', (json.dumps({'phase': 'retiring'}),))
        with patch.object(deployment, 'ROOT_UID', os.getuid()), self.assertRaisesRegex(ValueError, 'active or need recovery'):
            deployment.drained(state, self.policy)
        with closing(sqlite3.connect(state / 'ledger/assignments.sqlite')) as db, db:
            db.execute('UPDATE assignments SET data=?', (json.dumps({'phase': 'retired'}),))
        (state / 'native/qualification-unknown.json').write_text('{}')
        with patch.object(deployment, 'ROOT_UID', os.getuid()), self.assertRaisesRegex(ValueError, 'native resources'):
            deployment.drained(state, self.policy)

    def test_simulated_install_drain_recovery_removal_and_replacement(self):
        # The service manager and privileged identity are injected. All files
        # stay in the synthetic root. No real launchctl or account command runs.
        state = self.root / 'state'
        install = self.root / 'installed'
        policy = self.root / 'policy.json'
        plist = self.root / 'service.plist'
        socket = self.root / 'socket'
        loaded = False
        commands = []

        def system(*words):
            nonlocal loaded
            commands.append(words)
            if words[:2] == ('/bin/launchctl', 'bootstrap'):
                loaded = True
            elif words[:2] == ('/bin/launchctl', 'bootout'):
                loaded = False
            elif words[-1] != '--verify-retired':
                self.fail('unexpected native command')
            return b''

        self.policy['supervisorUID'] = os.getuid()
        self.policy['toolkit'] = str(install / 'toolkit')
        replacements = dict(STATE=state, INSTALL=install, POLICY=policy, PLIST=plist, SOCKET=socket,
                            TOOLKIT=install / 'toolkit', PYTHON=install / 'runtime/bin/python3',
                            ENTRY=install / 'service.py', ROOT_UID=os.getuid(),
                            trusted_parent=Mock(), system=system, hardware=lambda: 'synthetic-parent',
                            launch_state=lambda: 'loaded' if loaded else 'stopped')
        with patch.multiple(deployment, **replacements):
            self.archive = self.root / 'synthetic-deployment.zip'
            deployment.stage(self.checkout, self.runtime, self.archive)
            plan = self.review()
            with patch.object(deployment, 'unpack', side_effect=OSError('interrupted extraction')):
                with self.assertRaisesRegex(OSError, 'interrupted extraction'):
                    deployment.install(self.archive, plan)
            self.assertFalse(loaded)
            self.assertEqual(deployment.receipt(), plan)
            deployment.install(self.archive, plan)
            self.assertTrue(loaded)
            deployment.validate_installed(plan)
            deployment.install(self.archive, plan)
            self.assertEqual(len(commands), 1)
            # Read-only validation rejects writable or changed installed files.
            target = install / 'service.py'
            target.chmod(0o666)
            with self.assertRaisesRegex(ValueError, 'untrusted installed code'):
                deployment.validate_installed(plan)
            target.chmod(0o644)
            with self.assertRaisesRegex(ValueError, 'stale'):
                deployment.lifecycle('drain', 'incorrect-plan')
            drain = deployment.lifecycle_plan('drain')
            deployment.lifecycle('drain', drain['planId'])
            self.assertTrue((state / 'draining').exists())
            with closing(sqlite3.connect(state / 'ledger/assignments.sqlite')) as db, db:
                db.execute('CREATE TABLE qualifications (generation TEXT)')
                db.execute('CREATE TABLE assignments (data TEXT)')
                db.execute('INSERT INTO assignments VALUES (?)', (json.dumps({'phase': 'retiring'}),))
            remove = deployment.lifecycle_plan('remove')
            with self.assertRaisesRegex(ValueError, 'active or need recovery'):
                deployment.lifecycle('remove', remove['planId'])
            self.assertTrue(loaded)
            socket.write_bytes(b'synthetic stopped socket boundary')
            identity = {'device': 1, 'inode': 2, 'group': 20}
            connection = MagicMock()
            connection.__enter__.return_value.connect_ex.return_value = errno.ECONNREFUSED
            with patch.object(deployment, 'socket_identity', return_value=identity), \
                    patch.object(deployment.socket, 'socket', return_value=connection):
                deployment.record_socket(plan)
                recover = deployment.lifecycle_plan('recover')
                deployment.lifecycle('recover', recover['planId'])
            self.assertTrue(loaded)
            self.assertFalse(socket.exists())
            self.assertTrue(list(state.glob('socket-evidence-*.json')))
            with closing(sqlite3.connect(state / 'ledger/assignments.sqlite')) as db, db:
                self.assertEqual(json.loads(db.execute('SELECT data FROM assignments').fetchone()[0])['phase'], 'retiring')
                db.execute('UPDATE assignments SET data=?', (json.dumps({'phase': 'retired'}),))
            registry = Path(self.policy['registry'])
            registry.write_text(json.dumps({'parentId': 'synthetic-parent', 'registrations': [], 'attempts': {}}))
            with patch.object(deployment.shutil, 'rmtree', side_effect=OSError('interrupted removal')):
                with self.assertRaisesRegex(OSError, 'interrupted removal'):
                    deployment.lifecycle('remove', remove['planId'])
            self.assertFalse(loaded)
            self.assertTrue((state / 'removing.json').exists())
            deployment.lifecycle('remove', remove['planId'])
            self.assertFalse(loaded)
            self.assertFalse(install.exists())
            self.assertTrue((state / 'ledger/assignments.sqlite').exists())
            deployment.lifecycle('remove', remove['planId'])
            self.policy['pools']['cli-tests']['generation'] = 'b' * 32
            upgrade = deployment.review(self.archive, self.signature, self.key, self.pin,
                                        json.dumps(self.policy).encode(), parent='synthetic-parent',
                                        verify=Mock(), replaces=plan['planId'])
            deployment.install(self.archive, upgrade)
            self.assertTrue(loaded)
            self.assertTrue((state / plan['planId'] / 'removed.json').exists())
            self.assertTrue((state / 'ledger/assignments.sqlite').exists())
