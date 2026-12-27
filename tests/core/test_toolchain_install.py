import host_isolation  # noqa: F401

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from queuekeeper import toolchain_install, toolchain_safety, toolchains


class Installation(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.safety = Mock(wraps=toolchain_safety, APPROVE=toolchain_safety.APPROVE)
        self.safety.discover = Mock(return_value={'requirements': [], 'uncertainties': [], 'common': []})
        self.safety.conflicts = Mock(return_value=[])
        self.safety.approval = Mock(return_value=None)
        self.works = {'tools': {}, 'versions': {}, 'linked': {}, 'asked': []}
        self.safety.state = Mock(side_effect=lambda *_: self.works)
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

    def test_archive_links_stay_inside(self):
        def archive(kind, *members):
            path = self.directory / f'archive.{kind}'
            if kind == 'tar':
                with tarfile.open(path, 'w') as package:
                    for name, leads_to in members:
                        member = tarfile.TarInfo(name)
                        if leads_to is None:
                            member.size = 4
                            package.addfile(member, io.BytesIO(b'data'))
                        else:
                            member.type, member.linkname = tarfile.SYMTYPE, leads_to
                            package.addfile(member)
            else:
                with zipfile.ZipFile(path, 'w') as package:
                    for name, leads_to in members:
                        member = zipfile.ZipInfo(name)
                        member.external_attr = (0o100644 if leads_to is None else 0o120755) << 16
                        package.writestr(member, 'data' if leads_to is None else leads_to)
            return path
        # As in a macOS framework, with a link to a file through another link, named before both.
        framework = [('F/Qt', 'Versions/Current/Qt'), ('F/Versions/Current', 'A'), ('F/Versions/A/Qt', None)]
        file = ('F/Versions/A/Qt', None)
        for kind in ('tar', 'zip'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.directory) as target:
                toolchain_install.extract(archive(kind, *framework), Path(target))
                self.assertEqual((Path(target) / 'F/Qt').read_bytes(), b'data')
            for members in ([file, ('out', '../outside')], [file, ('out', '/etc')], [file, ('gone', 'F/absent')],
                            [file, ('F/up', '..'), ('out', 'F/up/../../outside')], [file, ('loop', 'loop')],
                            [file, ('out', '/private/tmp'), ('out/written', '../F')]):
                with self.subTest(kind=kind, members=members), tempfile.TemporaryDirectory(dir=self.directory) as target:
                    with self.assertRaisesRegex(ValueError, 'Unsafe archive'):
                        toolchain_install.extract(archive(kind, *members), Path(target))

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

    def test_a_broken_tool_of_another_project_stops_installation(self):
        def shared(verdict, version):
            return {'tools': {('other', 'docs', 'node'): {'verdict': verdict, 'version': version}}, 'versions': {}, 'linked': {}, 'asked': []}
        self.safety.state.side_effect = [shared('ok', '26.1'), shared('wrong version', '27.0')]
        result = self.execute(self.install)
        self.assertFalse(result['passed'])
        self.assertEqual([(each['name'], each['from'], each['to']) for each in result['broken']],
                         [('other/docs/node', '26.1', '27.0')])
        self.assertIn('Installing book/quarto broke other/docs/node.', result['error'])
        self.assertEqual(self.called, ['quarto'])

    def test_a_step_that_needs_approval_runs_only_with_it(self):
        self.safety.approval.side_effect = lambda snapshot, step, env: {
            'tool': 'book/quarto', 'reasons': ['it upgrades installed packages'], 'dependents': ['node'],
            'upgrades': [{'name': 'llhttp', 'from': '9.4', 'to': '9.5'}]} if step['tool'] == 'quarto' else None
        result = self.execute(self.install)
        quarto = result['toolchains']['book']['quarto']
        self.assertEqual(quarto['action'], 'refused')
        self.assertIn('llhttp 9.4 -> 9.5', quarto['detail'])
        self.assertIn('node', quarto['detail'])
        self.assertIn('--allow-shared-changes', quarto['detail'])
        self.assertEqual(self.called, [])
        self.safety.state.assert_not_called()
        result = toolchain_install.execute(self.plan, {}, {}, toolchains=toolchains, safety=self.safety,
                                           provider=self.install, approved=True)
        self.assertTrue(result['passed'])
        self.assertEqual(self.called, ['quarto', 'tinytex'])
        self.assertEqual(self.safety.state.call_args_list[0].args[-1], ['node', 'llhttp'])

    def test_an_owner_step_needs_no_approval_from_setup(self):
        self.steps[0]['needs'] = ['administrator']
        self.safety.approval.return_value = {'tool': 'x', 'reasons': ['unknown'], 'upgrades': [], 'dependents': []}
        self.assertEqual(self.execute(self.install)['toolchains']['book']['quarto']['action'], 'owner')
        self.safety.approval.assert_not_called()

    def test_a_tool_that_already_failed_elsewhere_does_not_stop_an_installation(self):
        self.works = {'tools': {('other', 'docs', 'node'): {'verdict': 'missing'}}, 'versions': {}, 'linked': {'node': ['a']}, 'asked': []}
        result = self.execute(self.install)
        self.assertTrue(result['passed'])
        self.assertEqual(self.called, ['quarto', 'tinytex'])

    def test_command_and_brew_use_exact_plan_argv(self):
        for argv in (['brew', 'install', 'quarto'], ['brew', 'install', '--cask', 'quarto'],
                     ['quarto', 'install', 'tinytex', '--no-prompt']):
            with self.subTest(argv=argv), patch.object(toolchain_install.subprocess, 'run') as run:
                toolchain_install.execute_provider({'provider': 'command', 'argv': argv}, toolchain_safety.homebrew({'PATH': '/custom'}), {})
                self.assertEqual(run.call_args.args[0], argv)
                self.assertEqual(run.call_args.kwargs['env']['PATH'], '/custom')
                self.assertEqual(run.call_args.kwargs['env']['HOMEBREW_NO_INSTALL_CLEANUP'], '1')
                self.assertEqual(run.call_args.kwargs['stdin'], toolchain_install.subprocess.DEVNULL)

    def test_sender_keeps_large_scripts_out_of_ssh_arguments(self):
        from queuekeeper import remote, toolchain_plan
        self.plan.update({'project': 'demo', 'host': 'mac', 'source': 'origin/main', 'revision': 'abc'})
        payload = {'install.sh': 'private-script-contents' * 4000}
        response = Mock(returncode=0, stdout=json.dumps({'passed': False, 'error': 'owner needed'}), stderr='')
        known = [{'project': 'other', 'revision': 'def', 'toolchains': {}}]
        with patch.object(toolchain_plan, 'build', return_value=self.plan), \
                patch.object(toolchain_plan, 'known', return_value=known), \
                patch.object(toolchain_install, 'script_bytes', return_value=payload), \
                patch.object(remote, 'ssh', return_value=response) as ssh:
            self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', json_output=True), 1)
            sent = ssh.call_args
            response.stdout = json.dumps({'passed': False, 'error': 'Installing a/b broke c.', 'upgraded': [], 'broken': [
                {'name': "Homebrew's node", 'verdict': 'missing libraries', 'path': None, 'from': '26.13.1', 'to': '26.13.1'}]})
            with patch.object(remote, 'called', return_value='studio'), contextlib.redirect_stderr(io.StringIO()) as said, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', approved=True), 1)
            approved = json.loads(ssh.call_args.kwargs['input'])['request']['approved']
        self.assertTrue(approved)
        self.assertIn('qk farm pause studio', said.getvalue())
        self.assertIn("Homebrew's node: missing libraries, version 26.13.1 before, 26.13.1 now", said.getvalue())
        self.assertIn('--rev abc --allow-shared-changes', said.getvalue())
        self.assertNotIn('private-script-contents', sent.args[1])
        request = json.loads(sent.kwargs['input'])['request']
        self.assertFalse(request['approved'])
        self.assertEqual(request['scripts'], payload)
        self.assertEqual(request['plan']['known'], known)
