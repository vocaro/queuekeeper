"""Host-side evidence for a workload, independent of the disposable checkout."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

from . import count_history, farm, offload_host, remote


EXPORTS = ('run.log', 'compile.log', 'provision.log', 'source.json')


class Pending(ValueError):
    """A dispatch may still own an environment. Do not allocate a replacement."""


def write(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
            fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def path_of(root, dispatch):
    return remote.store(root) / 'isolated-attempts' / f'{dispatch}.json'


def begin(root, mac, registration, workload, dispatch, entries=()):
    path = path_of(root, dispatch)
    identity = workload.identity()
    safe_identity = {key: value for key, value in identity.items() if key != 'arguments'}
    record = {'version': 1, 'dispatch': dispatch, 'workload': safe_identity,
              'requested': identity['isolation'], 'parentId': mac['id'], 'hostSelector': mac['name'],
              'physicalHost': mac['name'] if mac['ssh'] else offload_host.mac_name(),
              'ranOn': mac['name'] if mac['ssh'] else remote.HERE, 'entries': list(entries),
              'provider': registration['provider'], 'profile': registration['profile'],
              'profileRevision': registration['revision'], 'contract': registration['contract'],
              'state': 'pending', 'stage': 'delivery', 'outcome': 'no-verdict'}
    if registration.get('desktopProtocol'): record['desktopProtocol'] = registration['desktopProtocol']
    with remote.results_lock(path.parent, workload.lane):
        for previous in path.parent.glob('*.json'):
            old = json.loads(previous.read_text())
            if old.get('state') != 'pending' or old['workload']['lane'] != workload.lane:
                continue
            # Independent tested revisions may run beside each other. A lost dispatcher for the
            # same revision must be resolved on its original physical Mac before a fresh attempt.
            if old['workload']['project'] != identity['project'] and not set(entries).intersection(old.get('entries', ())):
                continue
            parents = [*farm.read(), farm.environment_parent('here')]
            parent = next((item for item in parents if item['id'] == old['parentId']), None)
            try:
                ended = remote.environment_attempt(parent, old['dispatch']) if parent else None
            except (OSError, ValueError, remote.Unavailable): ended = None
            if not ended or ended.get('state') != 'released':
                write(path, {**record, 'state': 'blocked', 'stage': 'recovery', 'blockedBy': old['dispatch'],
                             'blockedPhysicalHost': old['physicalHost'], 'blockedHostSelector': old.get('hostSelector')})
                raise Pending(f"isolated dispatch {old['dispatch']} may still be live on {old['physicalHost']}; "
                              'resolve the original attempt with qk doctor --isolation before retrying')
            write(previous, {**old, 'state': 'released', 'attempt': ended['id'], 'outcome': 'no-verdict',
                             'history': ended.get('history', []), 'cleanup':
                             'confirmed' if ended.get('absenceConfirmed') else 'unused'})
        write(path, record)
    return path, record


def finish(root, path, record, public, evidence, definition, *, whole):
    """Accept results only from the trusted delivery channel and the selected registration."""
    if (not isinstance(public, dict) or public.get('dispatch') != record['dispatch']
            or public.get('parentId') != record['parentId'] or public.get('state') != 'released'
            or public.get('absenceConfirmed') is not True or not offload_host.attempt_id(public.get('id'))
            or any(public.get(key) != record[key] for key in ('provider', 'profile', 'profileRevision'))):
        raise Pending('isolated receiver did not confirm the original environment and its disposal; inspect with qk doctor --isolation')
    result = public.get('result')
    version = public.get('providerVersion')
    record.update(state='released', attempt=public['id'], actual=record['requested'], cleanup='confirmed',
                  history=public.get('history', []), job=public.get('job', {}),
                  providerImplementation=record['workload']['toolkit'],
                  providerVersion=version if offload_host.environment_label(version) else None)
    if offload_host.environment_label(public.get('physicalHost')):
        record['physicalHost'] = public['physicalHost']
    files = evidence.get('files') if isinstance(evidence, dict) else None
    record['artifacts'] = sorted(name for name in files if name in EXPORTS) if isinstance(files, list) else []
    valid_files = (isinstance(files, list) and len(files) == len(record['artifacts'])
                   and 'source.json' in files and any(name in files for name in ('run.log', 'compile.log')))
    record['artifactReferences'] = [dict(parentId=record['parentId'], attempt=record['attempt'], file=name)
                                    for name in record['artifacts']]
    durations = {}
    for first, second in zip(record['history'], record['history'][1:]):
        seconds = (datetime.fromisoformat(second['at']) - datetime.fromisoformat(first['at'])).total_seconds()
        durations[first['state']] = durations.get(first['state'], 0) + max(0, seconds)
    record['phaseSeconds'] = durations
    source = evidence.get('source') if isinstance(evidence, dict) else None
    status, receipt = 3, None
    if (valid_files and public.get('desktopProtocol') == record.get('desktopProtocol')
            and isinstance(result, dict) and isinstance(source, dict) and evidence.get('complete') is True
            and evidence.get('valid') is True):
        status = result.get('exitCode')
        if type(status) is not int: status = 3
        elif status == 0 and source.get('outcome') != 'passed': status = 3
        elif status not in (0, 1, 2): status = 3
        elif status and source.get('outcome') not in ('failed', 'build-failed'): status = 3
        tests = source.get('tests')
        record['tests'] = {key: tests[key] for key in ('executed', 'skipped', 'failed', 'unmeasured')
                           if isinstance(tests, dict) and type(tests.get(key)) is int and tests[key] >= 0}
        record['outcome'] = 'passed' if status == 0 else 'failed' if status != 3 else 'no-verdict'
        receipt = {'project': {'revision': record['workload']['project'], 'workingChangesSHA256': remote.CLEAN},
                   'toolkit': {'revision': record['workload']['toolkit'], 'workingChangesSHA256': remote.CLEAN},
                   'mac': record['physicalHost'], 'isolation': record, 'tests': record['tests'],
                   'outcome': record['outcome']}
        if status == 0 and definition.get('minimumTests') is not None:
            minimum, executed = definition['minimumTests'], record['tests'].get('executed', 0)
            if executed < minimum or definition.get('exactTests') and executed != minimum:
                print(f'queuekeeper: isolated lane executed {executed} tests, needs {minimum}', flush=True)
                status = 2
                record['outcome'] = receipt['outcome'] = 'failed'
                record['stage'] = 'test-count'
        if status == 0 and whole and not definition.get('exactTests'):
            why = count_history.dropped(root, remote.store(root), record['workload']['lane'], receipt, remote.HERE,
                                        say=print)
            if why:
                print(f'queuekeeper: {why}', flush=True)
                status = 2
                record['outcome'] = receipt['outcome'] = 'failed'
                record['stage'] = 'test-count'
    if status == 3:
        states = {event['state'] for event in record['history']}
        record['stage'] = ('setup' if 'running' not in states else 'collection' if not source or not valid_files else 'execution')
    elif record.get('stage') != 'test-count': record['stage'] = 'work'
    record['exitStatus'] = status
    write(path, record)
    if whole and status in (0, 1, 2):
        commit, lane = record['workload']['project'], record['workload']['lane']
        try:
            remote.keep(remote.store(root) / commit, lane,
                        {'commit': commit, 'head': commit, 'lane': lane, 'ranOn': record['ranOn'],
                         'mac': record['physicalHost'], 'toolkit': record['workload']['toolkit'],
                         'result': {'exitStatus': status, 'outcome': receipt['outcome'], 'receipt': receipt}})
        except (OSError, ValueError, RuntimeError) as error:
            print(f'queuekeeper: isolated history could not be kept: {type(error).__name__}')
            status = 3
            write(path, {**record, 'stage': 'receipt', 'exitStatus': status, 'outcome': 'no-verdict'})
    return status


def verified(record, lane, request, head, dispatch=None):
    """A worker may accept only the confirmed result of the selected environment and workload."""
    workload = record.get('workload', {})
    provider = 'tart' if request.kind == 'clean-vm' else 'users'
    return (record.get('version') == 1 and offload_host.attempt_id(record.get('dispatch'))
            and (dispatch is None or record['dispatch'] == dispatch) and offload_host.attempt_id(record.get('attempt'))
            and offload_host.environment_label(record.get('parentId')) and record.get('provider') == provider
            and record.get('profile') == request.profile and type(record.get('profileRevision')) is int
            and record['profileRevision'] > 0 and record.get('requested') == record.get('actual') == str(request)
            and record.get('state') == 'released' and record.get('cleanup') == 'confirmed'
            and workload.get('lane') == lane and workload.get('project') == head and bool(workload.get('toolkit'))
            and ((record.get('exitStatus') == 0 and record.get('outcome') == 'passed')
                 or (record.get('exitStatus') in (1, 2) and record.get('outcome') == 'failed')))
