"""Host-side evidence for a workload, independent of the disposable checkout."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

from . import count_history, farm, offload_host, providers, remote


EXPORTS = ('run.log', 'compile.log', 'provision.log', 'source.json')


class ProjectBusy(ValueError):
    """The originating project's shared dispatch journal is at its configured VM limit."""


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


def project_usage(root):
    """Read a conservative snapshot of the originating project's unresolved VM dispatches."""
    directory = remote.store(root) / 'isolated-attempts'
    return sum(1 for path in directory.glob('*.json') if (
        (record := json.loads(path.read_text())).get('provider') == 'tart' and record.get('state') == 'pending'))


def begin(root, mac, registration, workload, dispatch, entries=(), *, vm_policy=None):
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
    if vm_policy and registration['provider'] == 'tart':
        record['vmPolicy'] = vm_policy
    if registration.get('desktopProtocol'): record['desktopProtocol'] = registration['desktopProtocol']
    if offload_host.environment_mode(registration['contract']) == offload_host.FRESH_MODE:
        record.update(mode=offload_host.FRESH_MODE, provisioningId=registration['provisioningId'],
                      unknownGuestFacts=list(offload_host.UNKNOWN_FRESH_FACTS))
    with remote.results_lock(path.parent, "project-vm-attempts"):
        if path.exists():
            existing = json.loads(path.read_text())
            # Only an attempt that never left project admission may reuse its dispatch
            # identifier while waiting for the project limit.
            if (existing.get("state") != "not-started" or existing.get("stage") != "project-vm-limit"
                    or any(existing.get(key) != record.get(key) for key in
                           ("workload", "requested", "parentId", "provider", "profile", "profileRevision", "vmPolicy"))):
                raise Pending(f"isolated dispatch {dispatch} already has a receipt; follow the original attempt")
        cap = vm_policy.get('maxConcurrent') if vm_policy else None
        pending = []
        for previous in path.parent.glob('*.json'):
            old = json.loads(previous.read_text())
            if old.get('state') == 'pending':
                pending.append((previous, old))
        vm = registration['provider'] == 'tart'
        active_caps = []
        # A worktree with a looser or earlier policy cannot bypass the cap of an
        # already pending VM dispatch from the same repository.
        capped = vm and (cap is not None or any(old.get('provider') == 'tart' and
                     (old.get('vmPolicy') or {}).get('maxConcurrent') is not None for _, old in pending))
        occupied = 0
        for previous, old in pending:
            same_work = (old['workload']['lane'] == workload.lane and
                         (old['workload']['project'] == identity['project'] or
                          set(entries).intersection(old.get('entries', ()))))
            counts = capped and old.get('provider') == 'tart'
            if not (same_work or counts):
                continue
            parents = [*farm.read(), farm.environment_parent('here')]
            parent = next((item for item in parents if item['id'] == old['parentId']), None)
            try:
                ended = remote.environment_attempt(parent, old['dispatch']) if parent else None
            except (OSError, ValueError, remote.Unavailable): ended = None
            if not ended or ended.get('state') != 'released' or not offload_host.attempt_id(ended.get('id')):
                if same_work:
                    write(path, {**record, 'state': 'blocked', 'stage': 'recovery', 'blockedBy': old['dispatch'],
                                 'blockedPhysicalHost': old['physicalHost'], 'blockedHostSelector': old.get('hostSelector')})
                    raise Pending(f"isolated dispatch {old['dispatch']} may still be live on {old['physicalHost']}; "
                                  'resolve the original attempt with qk doctor --isolation before retrying')
                occupied += 1
                previous_cap = (old.get('vmPolicy') or {}).get('maxConcurrent')
                if previous_cap is not None:
                    if type(previous_cap) is not int or previous_cap < 1:
                        raise Pending("project VM concurrency evidence is invalid")
                    active_caps.append(previous_cap)
                continue
            write(previous, {**old, 'state': 'released', 'attempt': ended['id'], 'outcome': 'no-verdict',
                             'history': ended.get('history', []), **({'vmPerformance': ended['vmPerformance']} if ended.get('vmPerformance') else {}), 'cleanup':
                             'confirmed' if ended.get('absenceConfirmed') else 'unused'})
        caps = active_caps + ([cap] if cap is not None else [])
        if caps and occupied >= min(caps):
            limit = min(caps)
            write(path, {**record, 'state': 'not-started', 'stage': 'project-vm-limit', 'exitStatus': 75})
            raise ProjectBusy(f"project VM concurrency limit {limit} is occupied; waiting for confirmed cleanup")
        write(path, record)
    return path, record


def finish(root, path, record, public, evidence, definition, *, whole):
    """Accept results only from the trusted delivery channel and the selected registration."""
    if (not isinstance(public, dict) or public.get('dispatch') != record['dispatch']
            or public.get('parentId') != record['parentId'] or public.get('state') != 'released'
            or public.get('absenceConfirmed') is not True or not offload_host.attempt_id(public.get('id'))
            or any(public.get(key) != record[key] for key in ('provider', 'profile', 'profileRevision'))
            or public.get('mode', offload_host.STRICT_MODE) != record.get('mode', offload_host.STRICT_MODE)
            or public.get('provisioningId') != record.get('provisioningId')
            or public.get('systemKeychain') != record.get('contract', {}).get('systemKeychain')):
        raise Pending('isolated receiver did not confirm the original environment and its disposal; inspect with qk doctor --isolation')
    result = public.get('result')
    version = public.get('providerVersion')
    record.update(state='released', attempt=public['id'], actual=record['requested'], cleanup='confirmed',
                  history=public.get('history', []), job=public.get('job', {}),
                  providerImplementation=record['workload']['toolkit'],
                  providerVersion=version if offload_host.environment_label(version) else None)
    if type(public.get('receiverAdmissionSeconds')) in (int, float):
        record['receiverAdmissionSeconds'] = public['receiverAdmissionSeconds']
    if public.get('vmPerformance'):
        record['vmPerformance'] = public['vmPerformance']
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
        if parts := count_history.part_tests(tests): record['tests']['parts'] = parts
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
    with remote.results_lock(path.parent, "project-vm-attempts"):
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


def verified(record, lane, request, head, dispatch=None, *, vm_policy=None):
    """A worker may accept only the confirmed result of the selected environment and workload."""
    workload = record.get('workload', {})
    provider = providers.BY_KIND[request.kind]
    if provider == 'tart':
        from . import isolation
        default = isolation.vm_policy({})
        recorded = record.get('vmPolicy', default)
        if vm_policy is not None and recorded != vm_policy:
            return False
        if recorded != default:
            if (not isinstance(recorded, dict) or workload.get('vmPolicy') != recorded
                    or not offload_host.environment_label(workload.get('originParent'))):
                return False
            try:
                if isolation.vm_policy({"vmPolicy": {k: v for k, v in recorded.items() if v is not None}}) != recorded:
                    return False
            except ValueError:
                return False
            local = workload['originParent'] == record.get('parentId')
            if recorded['placement'] == 'local' and not local or recorded['placement'] == 'remote' and local:
                return False
    return (record.get('version') == 1 and offload_host.attempt_id(record.get('dispatch'))
            and (dispatch is None or record['dispatch'] == dispatch) and offload_host.attempt_id(record.get('attempt'))
            and offload_host.environment_label(record.get('parentId')) and record.get('provider') == provider
            and record.get('profile') == request.profile and type(record.get('profileRevision')) is int
            and record['profileRevision'] > 0 and record.get('requested') == record.get('actual') == str(request)
            and record.get('mode', offload_host.STRICT_MODE) == request.mode
            and request.matches(record.get('contract'))
            and (request.mode != offload_host.FRESH_MODE or (offload_host.provisioning_id(record.get('provisioningId'))
                 and record.get('unknownGuestFacts') == list(offload_host.UNKNOWN_FRESH_FACTS)))
            and record.get('state') == 'released' and record.get('cleanup') == 'confirmed'
            and workload.get('lane') == lane and workload.get('project') == head and bool(workload.get('toolkit'))
            and ((record.get('exitStatus') == 0 and record.get('outcome') == 'passed')
                 or (record.get('exitStatus') in (1, 2) and record.get('outcome') == 'failed')))
