"""Bounded, data-only serialization for the trusted isolated receiver and guest."""
import base64
import json
import re
import sys

from . import isolated_execution as execution, isolation

INPUT_LIMIT = execution.MAX_TREE * 4 // 3 + 1024 * 1024
OUTPUT_LIMIT = execution.MAX_EXPORT * 4 + 1024 * 1024


def bytes_out(value):
    return base64.b64encode(value).decode('ascii')


def bytes_in(value):
    return base64.b64decode(value, validate=True)


def encode(workload):
    def tree(value):
        return {'commit': value.commit, 'pack': bytes_out(value.pack)}
    return {'project': tree(workload.project), 'toolkit': tree(workload.toolkit),
            'siblings': [{'name': item.name, 'variable': item.variable, 'tree': tree(item.tree)}
                         for item in workload.siblings], 'lane': workload.lane,
            'requirement': workload.requirement._asdict(), 'arguments': list(workload.arguments),
            'expect': workload.expect,
            **({'vmPolicy': workload.vm_policy, 'originParent': workload.origin_parent} if workload.vm_policy else {})}


def decode(value):
    def tree(item):
        if set(item) != {'commit', 'pack'} or not re.fullmatch('[0-9a-f]{40}', item['commit']):
            raise ValueError('invalid tree')
        return execution.Tree(item['commit'], bytes_in(item['pack']))
    try:
        required = {'project', 'toolkit', 'siblings', 'lane', 'requirement', 'arguments', 'expect'}
        if set(value) not in (required, required | {'vmPolicy', 'originParent'}):
            raise ValueError('invalid workload fields')
        project, toolkit = tree(value['project']), tree(value['toolkit'])
        siblings = tuple(execution.Sibling(item['name'], tree(item['tree']), item['variable']) for item in value['siblings'])
        for item in siblings:
            if (execution.safe_path(item.name).name != item.name or
                    item.name in ('project', 'toolkit', 'home', 'state', '.git-data')):
                raise ValueError('invalid sibling name')
            variable = item.variable
            if variable is not None and (not isinstance(variable, str) or not re.fullmatch(r'[A-Za-z_]\w*', variable) or
                    variable.startswith(('QUEUEKEEPER_', 'HEAVY_', 'GIT_', 'SSH_', 'PYTHON', 'DYLD_')) or
                    variable in ('PATH', 'HOME', 'TMPDIR', 'USER', 'LOGNAME', 'SHELL')):
                raise ValueError('invalid sibling variable')
        lane = value['lane']
        if execution.safe_path(lane).name != lane: raise ValueError('invalid lane')
        arguments, expect = value['arguments'], value['expect']
        if (not isinstance(arguments, list) or any(not isinstance(word, str) for word in arguments)
                or expect is not None and (type(expect) is not int or expect < 1)):
            raise ValueError('invalid workload options')
        if sum(len(item.pack) for item in (project, toolkit, *(s.tree for s in siblings))) > execution.MAX_TREE:
            raise ValueError('workload exceeds input limit')
        return execution.Workload(project, toolkit, siblings, lane, isolation.requirement('wire', value['requirement']),
                                  tuple(arguments), expect, value.get("vmPolicy"), value.get("originParent"))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise isolation.Invalid('invalid isolated wire workload') from error


def read_input():
    """Read a remote request frame without closing the sender's cancellation channel."""
    header = sys.stdin.buffer.read(8)
    length = int.from_bytes(header, 'big')
    if len(header) != 8 or not 0 < length <= INPUT_LIMIT:
        raise isolation.Invalid('isolated wire input exceeds limit')
    data = sys.stdin.buffer.read(length)
    if len(data) != length: raise isolation.Invalid('incomplete isolated wire input')
    return json.loads(data)


def pack(value):
    data = json.dumps(value, separators=(',', ':')).encode()
    if len(data) > INPUT_LIMIT: raise isolation.Invalid('isolated wire input exceeds limit')
    return data


def call(command, *, data=b'', timeout, limit=OUTPUT_LIMIT, canceled=lambda: False, keep_open=False,
         quiescent=False, on_output=None, **options):
    """Run a bounded transport process, without retaining unbounded pipe output or passing admission FDs."""
    import os
    import selectors
    import signal
    import subprocess
    import tempfile
    import threading
    import time

    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as incoming:
        if not keep_open:
            incoming.write(data)
            incoming.seek(0)
        with subprocess.Popen(command, stdin=subprocess.PIPE if keep_open else incoming,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True, **options) as child, selectors.DefaultSelector() as selector:
            if keep_open:
                def write_request():
                    try:
                        child.stdin.write(len(data).to_bytes(8, 'big'))
                        child.stdin.write(data)
                        child.stdin.flush()
                    except (OSError, ValueError): pass  # a closed receiver is reported by its exit/response
                threading.Thread(target=write_request, daemon=True).start()
            streams = {child.stdout: bytearray(), child.stderr: bytearray()}
            for stream in streams: selector.register(stream, selectors.EVENT_READ)
            try:
                while selector.get_map():
                    if canceled() or time.monotonic() >= deadline:
                        raise TimeoutError('isolated transport was interrupted or timed out')
                    for key, _ in selector.select(min(0.2, max(0, deadline - time.monotonic()))):
                        chunk = os.read(key.fd, 65536)
                        if not chunk: selector.unregister(key.fileobj)
                        else:
                            streams[key.fileobj].extend(chunk)
                            if sum(map(len, streams.values())) > limit:
                                raise ValueError('isolated transport output exceeds its limit')
                            if on_output is not None:
                                on_output('stdout' if key.fileobj == child.stdout else 'stderr', chunk)
                child.wait(timeout=max(0, deadline - time.monotonic()))
                if quiescent:
                    try: os.killpg(child.pid, 0)
                    except ProcessLookupError: pass
                    else:
                        os.killpg(child.pid, signal.SIGKILL)
                        raise ValueError('isolated workload left running processes')
                return subprocess.CompletedProcess(command, child.returncode, *map(bytes, streams.values()))
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
                if child.stdin is not None:
                    child.stdin.close()
