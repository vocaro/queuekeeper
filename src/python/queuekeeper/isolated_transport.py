"""Dispatch to an already installed, trusted toolkit on a physical farm Mac."""
import contextlib
import json
import os
import signal
import threading
from pathlib import Path
import shlex
import subprocess
import sys
import time

from . import isolated_execution as execution, isolated_wire as wire, isolation, offload_host as host, processes, remote, resources

VERSION = 1
REASON_LIMIT = 500

# The receiving login shell selects an operator-owned location. Never import a candidate
# checkout or execute a sender-supplied program on the parent. -I ignores Python startup paths.
RECEIVER = """import sys
sys.path.insert(0, sys.argv[1] + '/src/python')
from queuekeeper import checkout
checkout.activate(sys.argv[1])
from queuekeeper import isolated_transport
isolated_transport.main(sys.argv[2])
"""


def send(root, mac, registration, workload, dispatch, *, if_free=False):
    name = remote.checkout_name(root)
    if not host.environment_label(name): raise isolation.Unavailable('unmapped remote project directory')
    request = {'version': VERSION, 'parentId': mac['id'], 'registration': registration,
               'project': name, 'workload': wire.encode(workload), 'dispatch': dispatch, 'ifFree': if_free,
               # The run's arrival, as an age since the Macs' clocks may differ, and the place it holds there.
               'requestAge': max(0.0, time.time() - resources.request_started()), 'place': resources.request_place()}
    script = ('base="${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}"; '
              'case "$base" in /*) ;; *) exit 78 ;; esac; '
              'exec python3 -I -c ' + shlex.quote(RECEIVER) + ' "$base/queuekeeper" "$base"')
    try:
        command = [*remote.SSH, '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no',
                   '-o', 'ClearAllForwardings=yes', *remote.moved(mac['ssh']), mac['ssh'], remote.login(script)]
        with processes.forwarding_signals():
            result = wire.call(command, data=wire.pack(request), timeout=86400 + 6600,
                               canceled=processes.requested, env=remote.environment(), keep_open=True)
        if len(result.stdout) > wire.OUTPUT_LIMIT or result.returncode != 0:
            raise ValueError('receiver did not confirm the attempt')
        answer = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise execution.NoVerdict(f'connection to physical parent lost; inspect dispatch {dispatch}') from error
    if answer.get('dispatch') != dispatch or answer.get('parentId') != mac['id']:
        raise execution.NoVerdict('remote isolated response does not identify the original dispatch')
    if answer.get('error') == 'busy': raise remote.Busy('remote isolated admission is busy')
    if answer.get('error') == 'unavailable':
        # A receiver older than its reason gives none.
        reason = ' '.join(str(answer.get('reason') or 'it gave no reason').split())[:REASON_LIMIT]
        raise isolation.Unavailable(f"{mac['name']} refused the isolated run: {reason}")
    if answer.get('error'): raise execution.NoVerdict(f'remote isolated attempt {dispatch} has no verdict')
    for stream, output in ((sys.stdout, answer.get('stdout', '')), (sys.stderr, answer.get('stderr', ''))):
        print(output, file=stream, end='', flush=True)
    return answer['attempt'], answer['evidence']


def watch_sender():
    # The sender keeps stdin open after the request. Loss of the SSH session is a
    # cancellation signal to this supervisor, which owns the admission and teardown.
    descriptor = sys.stdin.fileno()
    def disconnected():
        # A daemon blocked on Python's buffered stdin holds its lock while
        # the successful receiver exits. Use the raw descriptor so the
        # interpreter can shut down while the sender still holds stdin open.
        with contextlib.suppress(OSError):
            os.read(descriptor, 1)
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=disconnected, daemon=True).start()


def main(base):
    from io import StringIO
    output, errors = StringIO(), StringIO()
    request = wire.read_input()
    watch_sender()
    parent = host.hardware_id()
    dispatch = request['dispatch']
    answer = {'version': VERSION, 'parentId': parent, 'dispatch': dispatch}
    try:
        if (request['version'] != VERSION or request['parentId'] != parent or not host.environment_label(dispatch)
                or not host.environment_label(request['project']) or type(request['ifFree']) is not bool):
            raise isolation.Unavailable('remote isolated request does not match the receiving parent')
        root = Path(base) / request['project']
        if root.is_symlink() or root.exists() and not (root / '.git').exists():
            raise isolation.Unavailable('remote project checkout mapping is ambiguous')
        workload = wire.decode(request['workload'])
        if not execution.clean_tree(execution.config.TOOLKIT_ROOT, workload.toolkit.commit):
            raise isolation.Unavailable('its shared Queuekeeper checkout is at another revision than the one that sent the run, or has '
                                        'uncommitted changes')
        mac = {'id': parent, 'name': 'here', 'ssh': None}
        age, place = request.get('requestAge', 0), request.get('place')
        if (type(age) not in (int, float) or not 0 <= age < float('inf')
                or place is not None and not host.attempt_id(place)):
            raise isolation.Unavailable('the remote isolated request has no valid arrival or place')
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                resources.request_order(time.time() - age, place):
            attempt, evidence = execution.receive(root, mac, request['registration'], workload,
                                                  dispatch, if_free=request['ifFree'])
        answer.update(attempt=attempt, evidence=evidence, stdout=output.getvalue(), stderr=errors.getvalue())
    except remote.Busy: answer['error'] = 'busy'
    except isolation.Unavailable as error: answer.update(error='unavailable', reason=str(error)[:REASON_LIMIT])
    except Exception: answer['error'] = 'no-verdict'
    print(json.dumps(answer), flush=True)
