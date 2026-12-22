import host_isolation  # noqa: F401

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from queuekeeper import toolchain_install, toolchains


class Installation(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.safety = Mock()
        self.safety.conflicts.return_value = []
        self.safety.recheck.return_value = []
        self.steps = []
        for name, after in [('quarto', []), ('tinytex', ['quarto'])]:
            self.steps.append({'label': 'book', 'tool': name, 'provider': 'command', 'install': ['install', name],
                               'argv': ['install', name], 'after': after,
                               'verify': {'path': str(self.directory / name)}})
        self.plan = {'steps': self.steps, 'toolchains': {'book': {'tools': {
            step['tool']: {'verify': step['verify']} for step in self.steps}}}}
        self.called = []

    def install(self, step, env, scripts):
        self.called.append(step['tool'])
        (self.directory / step['tool']).touch()

    def execute(self, provider):
        return toolchain_install.execute(self.plan, {}, {}, toolchains=toolchains, safety=self.safety, provider=provider)

    def test_interruption_retry_and_agreement(self):
        def interrupted(step, env, scripts):
            if step['tool'] == 'tinytex':
                raise KeyboardInterrupt()
            self.install(step, env, scripts)
        with self.assertRaises(KeyboardInterrupt):
            self.execute(interrupted)
        self.assertEqual(self.called, ['quarto'])
        result = self.execute(self.install)
        self.assertEqual(result['toolchains']['book']['quarto']['action'], 'already verified')
        self.assertTrue(result['passed'])
        self.assertEqual(self.called, ['quarto', 'tinytex'])
        self.assertEqual(self.called, [step['tool'] for step in self.plan['steps']])

    def test_owner_step_and_conflict_block_dependents(self):
        self.steps[0]['needs'] = ['administrator']
        result = self.execute(self.install)
        self.assertFalse(result['passed'])
        self.assertEqual(result['toolchains']['book']['quarto']['step']['argv'], ['install', 'quarto'])
        self.assertEqual(result['toolchains']['book']['tinytex']['action'], 'blocked')
        self.assertEqual(self.called, [])
        self.safety.conflicts.return_value = ['other project']
        result = self.execute(self.install)
        self.assertEqual(result['toolchains']['book']['quarto']['action'], 'refused')
        self.assertNotIn('step', result['toolchains']['book']['quarto'])
        del self.steps[0]['needs']
        result = self.execute(self.install)
        self.assertEqual(result['toolchains']['book']['quarto']['action'], 'refused')
        self.assertEqual(self.called, [])

    def test_download_integrity_and_archive_traversal(self):
        target = self.directory / 'destination'
        step = {'url': 'https://example.invalid/download.zip', 'sha256': '0' * 64, 'directory': str(target)}
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as package:
            package.writestr('../outside', 'unsafe')
        payload = data.getvalue()
        def response(*args, **kwargs):
            reply = io.BytesIO(payload)
            reply.geturl = lambda: step['url']
            return reply
        with patch.object(toolchain_install.urllib.request, 'urlopen', side_effect=response):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                toolchain_install.download(step)
            step['sha256'] = hashlib.sha256(payload).hexdigest()
            with self.assertRaisesRegex(ValueError, 'Unsafe archive'):
                toolchain_install.download(step)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_script_integrity_is_checked_before_execution(self):
        step = {'provider': 'script', 'script': 'install.sh', 'scriptSHA256': '0' * 64, 'argv': ['./install.sh']}
        with patch.object(toolchain_install.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'Script does not match'):
                toolchain_install.execute_provider(step, {}, {'install.sh': 'c2NyaXB0'})
            run.assert_not_called()

    def test_verified_archive_publishes_and_never_replaces(self):
        destination = self.directory / 'destination'
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as package:
            member = zipfile.ZipInfo('bin/example')
            member.external_attr = 0o100755 << 16
            package.writestr(member, b'example')
        contents = data.getvalue()
        step = {'url': 'https://example.invalid/download.zip', 'sha256': hashlib.sha256(contents).hexdigest(),
                'directory': str(destination)}

        def response(*args, **kwargs):
            reply = io.BytesIO(contents)
            reply.geturl = lambda: step['url']
            return reply

        with patch.object(toolchain_install.urllib.request, 'urlopen', side_effect=response) as fetch:
            toolchain_install.download(step)
            self.assertEqual((destination / 'bin/example').read_bytes(), b'example')
            self.assertTrue((destination / 'bin/example').stat().st_mode & 0o111)
            with self.assertRaisesRegex(ValueError, 'already exists'):
                toolchain_install.download(step)
            self.assertEqual(fetch.call_count, 1)

    def test_shared_host_regression_stops_installation(self):
        def shared(verdict):
            return [{'project': 'other', 'revision': 'abc', 'label': 'docs', 'tools': {'node': {'verdict': verdict}}}]
        self.safety.recheck.side_effect = [shared('ok'), shared('missing')]
        result = self.execute(self.install)
        self.assertFalse(result['passed'])
        self.assertEqual(result['affected'], shared('missing'))
        self.assertEqual(self.called, ['quarto'])

    def test_command_and_brew_use_exact_plan_argv(self):
        for argv in (['brew', 'install', 'quarto'], ['brew', 'install', '--cask', 'quarto'],
                     ['quarto', 'install', 'tinytex', '--no-prompt']):
            with self.subTest(argv=argv), patch.object(toolchain_install.subprocess, 'run') as run:
                toolchain_install.execute_provider({'provider': 'command', 'argv': argv}, {'PATH': '/custom'}, {})
                self.assertEqual(run.call_args.args[0], argv)
                self.assertEqual(run.call_args.kwargs['env']['PATH'], '/custom')
                self.assertEqual(run.call_args.kwargs['stdin'], toolchain_install.subprocess.DEVNULL)

    def test_sender_keeps_large_scripts_out_of_ssh_arguments(self):
        from queuekeeper import remote, toolchain_plan
        self.plan.update({'project': 'demo', 'host': 'mac', 'source': 'origin/main', 'revision': 'abc'})
        payload = {'install.sh': 'private-script-contents' * 4000}
        response = Mock(returncode=0, stdout=json.dumps({'passed': False, 'error': 'owner needed'}), stderr='')
        with patch.object(toolchain_plan, 'build', return_value=self.plan), \
                patch.object(toolchain_install, 'script_bytes', return_value=payload), \
                patch.object(remote, 'ssh', return_value=response) as ssh:
            self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', json_output=True), 1)
        self.assertNotIn('private-script-contents', ssh.call_args.args[1])
        self.assertEqual(json.loads(ssh.call_args.kwargs['input'])['request']['scripts'], payload)
