"""Trusted bootstrap sent to the disposable guest, as source, over Tart's private control socket.

Only standard library imports are needed until the pinned toolkit has been staged.
The host never executes this entry point against project input.
"""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def main():
    limit = 256 * 1024 * 1024 * 4 // 3 + 1024 * 1024
    started = time.monotonic()
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit: raise ValueError('isolated guest input exceeds limit')
    request = json.loads(raw)
    wire_workload = request['workload']
    # Bootstrap the exact toolkit first, using only data and the guest's system Git.
    # The authenticated parent already verified the toolkit commit and Git object hashes.
    with tempfile.TemporaryDirectory(prefix='qk-guest-') as temporary:
        root = Path(temporary).resolve(strict=True)
        toolkit = root / 'bootstrap'
        toolkit.mkdir(mode=0o700)
        env = {'PATH': '/usr/bin:/bin', 'HOME': '/var/empty', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_ALLOW_PROTOCOL': ''}
        def git(*args, data=None):
            return subprocess.run(['/usr/bin/git', '-C', str(toolkit), '-c', 'core.hooksPath=/dev/null', *args],
                                  input=data, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  check=True, timeout=120)
        tree = wire_workload['toolkit']
        git('init', '--quiet', '--template=')
        git('index-pack', '--stdin', data=base64.b64decode(tree['pack'], validate=True))
        (toolkit / '.git/shallow').write_text(tree['commit'] + '\n')
        git('checkout', '--quiet', '--detach', tree['commit'])
        sys.path.insert(0, str(toolkit / 'src/python'))
        from queuekeeper import isolated_execution as execution, isolated_wire as wire
        workload = wire.decode(wire_workload)
        if not execution.clean_tree(toolkit, workload.toolkit.commit): raise ValueError('guest bootstrap toolkit differs')
        directory = root / 'attempt'
        directory.mkdir(mode=0o700)
        environment = execution.stage(directory, workload)
        environment['DEVELOPER_DIR'] = request['developer']
        if not request.get('desktop'):
            # The private RPC launcher selected a supported interpreter. Make
            # that same interpreter available without changing other command lookup.
            python_bin = root / 'python-bin'
            python_bin.mkdir(mode=0o700)
            (python_bin / 'python3').symlink_to(sys.executable)
            environment['PATH'] = str(python_bin) + ':' + environment['PATH']
        if network := request.get('network'):
            # The host proxies the hosts the operator approved, on this port (tart_relay). The secrets stay outside
            # the project and its artifacts, in this guest alone.
            proxy = f"http://127.0.0.1:{network['port']}"
            for name in ('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY'): environment[name] = environment[name.lower()] = proxy
            environment['NO_PROXY'] = environment['no_proxy'] = 'localhost,127.0.0.1,::1'
            secrets = root / 'secrets'
            secrets.mkdir(mode=0o700)
            for name, value in network['secrets'].items():
                with open(os.open(secrets / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                    stream.write(base64.b64decode(value, validate=True))
            environment['QUEUEKEEPER_GUEST_SECRETS'] = str(secrets)
        # Run the selected staged toolkit as a fresh process in the standard guest identity.
        selected = directory / 'toolkit'
        code = '''import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/toolkit/src/python')
from queuekeeper import checkout, isolated_execution, isolated_wire
checkout.activate(Path(sys.argv[1]) / 'toolkit')
workload = isolated_wire.decode(json.load(sys.stdin))
raise SystemExit(isolated_execution.guest_main(workload, Path(sys.argv[1]), desktop=sys.argv[2] == 'console'))
'''
        def stream_output(stream, data):
            print(json.dumps({'challenge': request['challenge'], 'attempt': request['attempt'],
                              'stream': stream, 'data': wire.bytes_out(data)}), flush=True)
        staged = time.monotonic()
        ran = wire.call([sys.executable, '-I', '-c', code, str(directory),
                         'console' if request.get('desktop') else 'cli'],
                        data=wire.pack(wire_workload), timeout=request['timeout'], limit=execution.MAX_EXPORT,
                        env=environment, cwd=directory / 'project', quiescent=True, on_output=stream_output)
        worked = time.monotonic()
        files = execution.collect_files(directory / 'project/.build/queuekeeper' / workload.lane, root=directory)
        print(json.dumps({'challenge': request['challenge'], 'attempt': request['attempt'],
                          'workload': workload.identity(), 'exitCode': ran.returncode,
                          'guestSeconds': {'staging': staged - started, 'workload': worked - staged,
                                           'collection': time.monotonic() - worked},
                          'files': {name: wire.bytes_out(value) for name, value in files.items()}}), flush=True)


if __name__ == '__main__':
    main()
