import host_isolation

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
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
        from queuekeeper import detached, remote, toolchain_plan
        self.plan.update({'project': 'demo', 'host': 'mac', 'source': 'origin/main', 'revision': 'abc'})
        payload = {'install.sh': 'private-script-contents' * 4000}
        response = {'passed': False, 'error': 'owner needed'}
        known = [{'project': 'other', 'revision': 'def', 'toolchains': {}}]
        with patch.object(toolchain_plan, 'build', return_value=self.plan), \
                patch.object(toolchain_plan, 'known', return_value=known), \
                patch.object(toolchain_install, 'script_bytes', return_value=payload), \
                patch.object(detached, 'run', side_effect=lambda *_, **__: (0, json.dumps(response).encode())) as run:
            self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', json_output=True), 1)
            sent = run.call_args
            response.update({'passed': False, 'error': 'Installing a/b broke c.', 'upgraded': [], 'broken': [
                {'name': "Homebrew's node", 'verdict': 'missing libraries', 'path': None, 'from': '26.13.1', 'to': '26.13.1'}]})
            with patch.object(remote, 'called', return_value='studio'), contextlib.redirect_stderr(io.StringIO()) as said, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', approved=True), 1)
            approved = json.loads(run.call_args.kwargs['data'])['request']['approved']
            for error, said_so in ((remote.Unavailable('cut off'), 'Nothing was installed: cut off'),
                                   (remote.Lost('no answer'), 'Installation outcome unknown: no answer')):
                run.reset_mock()
                run.side_effect = error
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(toolchain_install.install(self.directory, 'mac', ['book'], 'abc', json_output=True), 1)
                run.assert_called_once()
                self.assertEqual(json.loads(output.getvalue())['error'], said_so)
        self.assertTrue(approved)
        self.assertIn('qk farm pause studio', said.getvalue())
        self.assertIn("Homebrew's node: missing libraries, version 26.13.1 before, 26.13.1 now", said.getvalue())
        self.assertIn('--rev abc --allow-shared-changes', said.getvalue())
        self.assertNotIn('private-script-contents', ' '.join(sent.args[1]))
        self.assertNotIn('admission', json.loads(sent.kwargs['data']))
        request = json.loads(sent.kwargs['data'])['request']
        self.assertFalse(request['approved'])
        self.assertEqual(request['scripts'], payload)
        self.assertEqual(request['plan']['known'], known)


class FetchFirst(unittest.TestCase):
    """What setup downloads before it holds the Mac (vocaro/queuekeeper#714). Stand-ins for brew, qk and the tools note
    in `log` what ran, and whether admission was held then."""

    BREW = """\
        #!/bin/sh
        cd {root}
        new=$(cat version)
        case "$1 $2" in
        "install --dry-run") echo "==> Would install 1 formula:"; echo "rust $new (90MB)"
            echo "==> Would install 1 dependency for rust:"; echo "libpsl 0.23" ;;
        "--cache --formula") shift 2; for name; do echo "{root}/cache/$name--$new"; done ;;
        "fetch --formula") echo "$HELD brew $*" >> log; [ ! -e broken ] || exit 1
            shift 2; for name; do touch "cache/$name--$new"; done ;;
        "install rust") echo "$HELD brew $*" >> log; touch rust ;;
        "list --formula") ;;
        *) echo "unexpected: $*" >&2; exit 9 ;;
        esac
        """
    # Admission: it notes the label as `qk admissions` shows it, then runs the command as held.
    QK = """\
        import os, sys
        command = sys.argv[sys.argv.index('--') + 1:]
        assert sys.argv[3:6] == ['admit', '--here', '--exclusive']
        with open(os.environ['LOG'], 'a') as log: print('admitted', *command, file=log)
        for edit in os.environ.get('MEANWHILE', '').split(): open(edit, 'w').write('2.0')
        os.execve(command[0], command, {**os.environ, 'HELD': 'held'})
        """

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for name in ('bin', 'cache', 'queuekeeper/bin'): (self.root / name).mkdir(parents=True)
        (self.root / 'version').write_text('1.0')
        (self.root / 'log').touch()
        (self.root / 'queuekeeper/bin/qk').write_text(textwrap.dedent(self.QK))
        host_isolation.executable(self.root / 'bin/brew', textwrap.dedent(self.BREW).format(root=self.root))
        self.env = {'PATH': f"{self.root / 'bin'}:/usr/bin:/bin", 'QUEUEKEEPER_CHECKOUTS_DIR': str(self.root),
                    'HOME': str(self.root), 'LOG': str(self.root / 'log'), 'HELD': 'free',
                    'HEAVY_SLOT_DIR': str(self.root / 'slots')}
        self.tools = {}

    def brew(self, **settings):
        self.tools['rust'] = {'provider': 'brew', 'package': 'rust', 'argv': ['brew', 'install', 'rust'],
                              'verify': {'path': str(self.root / 'rust')}, **settings}

    def command(self, name='sdk', fetch='touch fetched', install='test -e fetched && touch sdk', **settings):
        noted = lambda what, script: ['sh', '-c', f'cd {self.root} && echo "$HELD {what} {name}" >> log && {script}']
        self.tools[name] = {'provider': 'command', 'fetch': noted('fetch', fetch), 'argv': noted('install', install),
                            'verify': {'path': str(self.root / name)}, **settings}

    def plan(self):
        return {'project': 'demo', 'revision': 'abc', 'known': [], 'toolchains': {'build': {'tools': {
                    name: {'verify': step['verify']} for name, step in self.tools.items()}}},
                'steps': [{'label': 'build', 'tool': name, **step} for name, step in self.tools.items()]}

    def fetch(self, approved=True, **options):
        # A file, since a command that fetches writes to the descriptor of sys.stderr.
        with (self.root / 'said').open('w') as said, contextlib.redirect_stderr(said):
            return toolchain_install.fetch(self.plan(), self.env, toolchains=toolchains, safety=toolchain_safety,
                                           approved=approved, **options)

    def setup_there(self, approved=True, **variables):
        """Run the receiving Mac's side of setup, and return its report and the lines of the log."""
        modules = {name: Path(module.__file__).read_text() for name, module in (
            ('toolchains', toolchains), ('toolchain_safety', toolchain_safety), ('toolchain_install', toolchain_install))}
        source = modules['toolchain_install']
        source = source[:source.rindex("\nif __name__ == '__main__':")] + '\nreceiver()\n'
        done = subprocess.run([sys.executable, '-c', source], env={**self.env, **variables}, text=True, capture_output=True,
                              input=json.dumps({'modules': modules, 'request': {
                                  'plan': self.plan(), 'scripts': {}, 'approved': approved}}))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.said = done.stderr
        return json.loads(done.stdout.splitlines()[-1]), (self.root / 'log').read_text().splitlines()

    def test_downloads_run_before_the_mac_is_held_and_admission_names_the_tools(self):
        self.brew()
        self.command()
        report, log = self.setup_there()
        self.assertTrue(report['passed'], (report, self.said))
        self.assertEqual(log, ['free brew fetch --formula rust libpsl', 'free fetch sdk',
                               'admitted ./install-toolchain demo/build: rust, sdk', 'held brew install rust', 'held install sdk'])
        # Again: nothing is fetched for what passes.
        report, log = self.setup_there()
        self.assertEqual(log[5:], ['admitted ./install-toolchain demo/build: checking only'])
        self.assertTrue(report['passed'])

    def install_here(self, **options):
        """`qk remote setup --host here` with this folder's stand-ins, and its report, output and errors. What the
        receiver's children print goes to the descriptor of sys.stderr."""
        from queuekeeper import config, detached, remote, toolchain_plan
        plan = {'host': 'here', 'source': 'origin/main', **self.plan()}
        report = {}
        with patch.dict('os.environ', self.env, clear=True), patch.object(config, 'TOOLKIT_ROOT', self.root / 'queuekeeper'), \
                patch.object(toolchain_plan, 'build', return_value=plan) as build, \
                patch.object(remote, 'ssh', side_effect=AssertionError('reached another Mac')), \
                patch.object(detached, 'run', side_effect=AssertionError('reached another Mac')), \
                (self.root / 'said').open('w+') as said, contextlib.redirect_stderr(said), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            status = toolchain_install.install(self.root, None, ['build'], None, kept=report, **options)
            said.seek(0)
            self.assertEqual(build.call_args.args[1], 'here')
            return status, report, output.getvalue(), said.read()

    def test_this_mac_is_set_up_as_another_is_with_its_own_queuekeeper(self):
        self.brew()
        self.command()
        # Another checkout than the one that runs here must not be the one that admits.
        self.env['QUEUEKEEPER_CHECKOUTS_DIR'] = str(self.root / 'elsewhere')
        (self.root / 'elsewhere').mkdir()
        status, report, output, said = self.install_here()
        self.assertEqual(status, 1)
        self.assertEqual(report['toolchains']['build']['sdk']['action'], 'refused')
        self.assertIn('--allow-shared-changes', report['toolchains']['build']['sdk']['detail'])
        self.assertIn('Recheck and resume: qk remote setup --toolchain build --host here --rev abc', said)
        self.assertFalse((self.root / 'sdk').exists())
        (self.root / 'rust').unlink()
        (self.root / 'log').write_text('')
        (self.root / 'cache/rust--1.0').unlink()
        status, report, output, said = self.install_here(approved=True)
        self.assertEqual((status, report['passed'], report['host']), (0, True, 'here'), said)
        self.assertEqual((self.root / 'log').read_text().splitlines(), [
            'free brew fetch --formula rust libpsl', 'free fetch sdk',
            'admitted ./install-toolchain demo/build: rust, sdk', 'held brew install rust', 'held install sdk'])
        self.assertIn('build: rust: ok (installed)', output)

    def test_a_break_on_this_mac_names_how_to_pause_it(self):
        (self.root / 'other').touch()
        self.tools['other'] = {'verify': {'path': str(self.root / 'other')}}
        self.command(fetch='true', install='rm other; touch sdk')
        status, report, _, said = self.install_here(approved=True)
        self.assertEqual((status, [each['name'] for each in report['broken']]), (1, ['demo/build/other']))
        self.assertIn('qk farm pause here', said)

    def test_a_failed_fetch_installs_nothing_and_never_asks_for_the_mac(self):
        self.command()
        self.brew()
        (self.root / 'broken').touch()
        report, log = self.setup_there()
        self.assertFalse(report['passed'])
        self.assertIn('Could not fetch build/rust. Nothing was installed', report['error'])
        self.assertEqual(report['toolchains']['build']['rust']['action'], 'not fetched')
        self.assertEqual(log, ['free fetch sdk', 'free brew fetch --formula rust libpsl'])

    def test_another_version_than_was_fetched_is_refused_once_the_mac_is_held(self):
        self.brew()
        report, log = self.setup_there(MEANWHILE=str(self.root / 'version'))
        self.assertFalse(report['passed'])
        rust = report['toolchains']['build']['rust']
        self.assertEqual(rust['action'], 'refused')
        self.assertIn('would now install what was not fetched: rust--2.0, libpsl--2.0', rust['detail'])
        self.assertNotIn('held brew install rust', log)

    def test_a_fetch_command_needs_the_same_approval_and_never_runs_for_an_owner_step(self):
        self.command()
        found = self.fetch(approved=False)
        self.assertEqual(found, {'fetched': {}, 'installs': []})
        self.command(needs=['license'])
        self.command('image', after=['sdk'])
        self.assertEqual(self.fetch(), {'fetched': {}, 'installs': []})
        self.assertEqual((self.root / 'log').read_text(), '')

    def test_a_fetch_that_needs_a_tool_not_yet_installed_waits_for_it_under_the_hold(self):
        self.brew()
        self.command(fetch='test -e rust && touch fetched', after=['rust'])
        report, log = self.setup_there()
        self.assertTrue(report['passed'], (report, self.said))
        self.assertEqual(log[1:], ['free fetch sdk', 'admitted ./install-toolchain demo/build: rust, sdk',
                                   'held brew install rust', 'held fetch sdk', 'held install sdk'])
        self.assertIn('build/sdk is fetched only once the tools it comes after are installed', self.said)

    def test_a_fetch_that_is_cut_off_keeps_no_download(self):
        self.command('first')
        self.command('second')
        staged = self.root / '.qk-download-first'
        staged.mkdir()
        with patch.object(toolchain_install, 'fetch_step', side_effect=[{'staged': str(staged)}, KeyboardInterrupt]), \
                self.assertRaises(KeyboardInterrupt):
            self.fetch()
        self.assertFalse(staged.exists())

    def test_a_fetch_command_that_breaks_a_tool_stops_setup(self):
        (self.root / 'other').touch()
        self.tools['other'] = {'verify': {'path': str(self.root / 'other')}}
        self.command(fetch='rm other')
        found = self.fetch()
        self.assertFalse(found['passed'])
        self.assertEqual([each['name'] for each in found['broken']], ['demo/build/other'])

    def test_fetching_ends_at_its_time_limit_with_everything_it_started(self):
        self.command(fetch='(sleep 4; touch late) & sleep 60')
        began = time.monotonic()
        found = self.fetch(limit=1)
        self.assertFalse(found['passed'])
        self.assertIn('timed out', found['toolchains']['build']['sdk']['detail'])
        self.assertLess(time.monotonic() - began, 30)
        time.sleep(4)
        self.assertFalse((self.root / 'late').exists())

    def test_a_download_is_staged_checked_and_only_then_published(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as package: package.writestr('bin/tool', 'x')
        target = self.root / 'tool'
        step = {'provider': 'download', 'url': 'https://example.invalid/tool.zip', 'directory': str(target),
                'sha256': hashlib.sha256(data.getvalue()).hexdigest(), 'verify': {'path': str(target)}}
        self.tools['tool'] = step
        self.command(fetch='test ! -e broken')
        def response(*args, **kwargs):
            reply = io.BytesIO(data.getvalue())
            reply.geturl = lambda: step['url']
            return reply
        staged = lambda: list(self.root.glob('.qk-download-*'))
        with patch.object(toolchain_install.urllib.request, 'urlopen', side_effect=response) as opened:
            # A later step's failure keeps no download.
            (self.root / 'broken').touch()
            self.assertFalse(self.fetch()['passed'])
            self.assertEqual(staged(), [])
            del self.tools['sdk']
            self.assertIn('time limit', self.fetch(limit=-1)['toolchains']['build']['tool']['detail'])
            self.assertEqual(staged(), [])
            fetched = self.fetch()['fetched']
            self.assertFalse(target.exists())
            opened.reset_mock()
            execute = lambda: toolchain_install.execute(self.plan(), {}, self.env, toolchains=toolchains,
                                                        safety=toolchain_safety, fetched=fetched)
            archive = staged()[0] / 'archive'
            whole = archive.read_bytes()
            archive.write_bytes(b'changed')
            self.assertIn('SHA-256', execute()['toolchains']['build']['tool']['detail'])
            archive.write_bytes(whole)
            self.assertTrue(execute()['passed'])
            opened.assert_not_called()
        self.assertEqual((target / 'bin/tool').read_text(), 'x')
        toolchain_install.discard(fetched)
        self.assertEqual(staged(), [])
