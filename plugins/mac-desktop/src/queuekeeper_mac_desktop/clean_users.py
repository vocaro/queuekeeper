"""Client for the optional, operator-installed clean-user account service.

The service is the authority for the private account ledger and all account operations.
The client never accepts account names, deletion paths, or privileged commands from a lane.
"""
from contextlib import contextmanager
import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time
import uuid

from queuekeeper import isolation, offload_host as host, isolated_execution as execution


VERSION = 1
SOCKET = Path('/Library/PrivilegedHelperTools/org.queuekeeper.clean-users.sock')
HOMES = Path('/private/var/db/queuekeeper-clean-users/homes')
MAX_FRAME = 360 * 1024 * 1024
GUARDS = ('name', 'uuid', 'uid', 'gid', 'groups', 'directoryGroups', 'home', 'homeDevice', 'homeInode', 'generation')


def fingerprint(account):
    return hashlib.sha256(json.dumps({key: account[key] for key in GUARDS}, sort_keys=True).encode()).hexdigest()


def account_identity(account, *, idle=False, fresh=False):
    """Reject missing or unsafe directory, filesystem, token, and process evidence."""
    if not isinstance(account, dict) or any(key not in account for key in GUARDS):
        raise ValueError('clean-user account identity is incomplete')
    name, uid = account['name'], account['uid']
    if (not isinstance(name, str) or not re.fullmatch(r'qkuser_[0-9a-f]{24}', name)
            or type(uid) is not int or uid < 501 or uid == os.getuid()
            or account['gid'] != 20 or account['groups'] != [20]
            or not isinstance(account['directoryGroups'], list) or 20 not in account['directoryGroups']
            or not set(account['directoryGroups']) <= {12, 20, 61, 100}
            or account['home'] != str(HOMES / name) or account.get('homeOwner') != uid
            or any(type(account[key]) is not int or account[key] <= 0 for key in ('homeDevice', 'homeInode'))
            or not isinstance(account['generation'], str) or not host.attempt_id(account['generation'])
            or not isinstance(account['uuid'], str)
            or any(account.get(key) is not False for key in ('admin', 'secureToken', 'volumeOwner', 'protected', 'loggedIn'))
            or any(account.get(key) is not True for key in ('homeSafe', 'uniqueUID', 'localAccount'))
            or type(account.get('processCount')) is not int or account['processCount'] < 0
            or idle and account['processCount'] != 0 or fresh and account.get('unused') is not True):
        raise ValueError('clean-user account guards do not establish a safe standard identity')
    try:
        if uuid.UUID(account['uuid']).int == 0: raise ValueError
    except (ValueError, AttributeError):
        raise ValueError('clean-user directory UUID is invalid') from None
    return fingerprint(account)


def trusted_socket(path):
    """The endpoint and every containing directory must be operator-controlled."""
    try:
        for parent in path.parents:
            info = parent.lstat()
            if info.st_uid != 0 or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022: return False
        info = path.lstat()
        return info.st_uid == 0 and stat.S_ISSOCK(info.st_mode) and not info.st_mode & 0o002
    except OSError:
        return False


def peer_uid(connection):
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None, use_errno=True).getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise ValueError('cannot authenticate the clean-user service')
    return uid.value


class Service:
    """Versioned, length-prefixed JSON over a local authenticated Unix socket."""
    def request(self, operation, fields, *, timeout, canceled=None, emit=None):
        deadline = time.monotonic() + timeout
        data = json.dumps({'version': VERSION, 'operation': operation, 'timeoutSeconds': timeout, **fields}).encode()
        if len(data) > MAX_FRAME or not trusted_socket(SOCKET):
            raise ValueError('clean-user service unavailable or request too large')

        def remaining():
            if canceled and canceled() is not None: raise InterruptedError('clean-user workload canceled')
            left = deadline - time.monotonic()
            if left <= 0: raise TimeoutError('clean-user service did not confirm the operation')
            connection.settimeout(min(left, 1))

        def send(data):
            pending = memoryview(data)
            while pending:
                remaining()
                try: count = connection.send(pending)
                except socket.timeout: continue
                if not count: raise ValueError('clean-user service disconnected')
                pending = pending[count:]

        def read(size):
            data = bytearray()
            while len(data) < size:
                remaining()
                try: block = connection.recv(min(size - len(data), 65536))
                except socket.timeout: continue
                if not block: raise ValueError('clean-user service disconnected')
                data.extend(block)
            return data

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            remaining()
            connection.connect(str(SOCKET))
            if peer_uid(connection) != 0: raise ValueError('clean-user service is not operator-owned')
            send(struct.pack('!I', len(data)))
            send(data)
            while True:
                size = struct.unpack('!I', read(4))[0]
                if not 0 < size <= MAX_FRAME: raise ValueError('invalid clean-user service frame size')
                frame = json.loads(read(size))
                if not isinstance(frame, dict) or frame.get('version') != VERSION:
                    raise ValueError('incompatible clean-user service response')
                if 'event' in frame and emit:
                    emit(frame['event'])
                    continue
                if frame.get('ok') is not True or not isinstance(frame.get('result'), dict):
                    raise ValueError(f'clean-user service refused or could not confirm {operation}')
                return frame['result']


def packed(workload):
    def tree(value): return {'commit': value.commit, 'pack': base64.b64encode(value.pack).decode('ascii')}
    return {'identity': workload.identity(), 'project': tree(workload.project), 'toolkit': tree(workload.toolkit),
            'siblings': [{'name': item.name, 'variable': item.variable, 'tree': tree(item.tree)}
                         for item in workload.siblings]}


class Provider:
    def __init__(self, service):
        self.service = service

    def health(self):
        from queuekeeper import __version__
        try:
            result = self.service.request('health', {}, timeout=2)
        except ValueError as error:
            if str(error) == 'incompatible clean-user service response':
                return {'state': 'version-mismatch', 'reason': 'clean-user service protocol differs from this toolkit'}
            return {'state': 'unverified', 'reason': 'clean-user service did not confirm its deployment health'}
        except (OSError, TimeoutError):
            return {'state': 'unverified', 'reason': 'clean-user service did not answer'}
        version = result.get('serviceVersion')
        if (not host.environment_label(version) or type(result.get('draining')) is not bool
                or type(result.get('qualificationPending')) is not bool
                or type(result.get('activeAssignments')) is not int or result['activeAssignments'] < 0):
            return {'state': 'unverified', 'reason': 'clean-user service returned invalid health evidence'}
        if version != __version__:
            state, reason = 'version-mismatch', 'installed service version differs from this toolkit'
        elif result['qualificationPending']:
            state, reason = 'recovery', 'a disposable qualification requires recovery'
        elif result['draining']:
            state, reason = 'draining', 'new clean-user claims are disabled'
        else:
            state, reason = 'available', 'installed service answered; profile qualification is separate'
        return {'state': state, 'reason': reason, 'serviceVersion': version,
                'activeAssignments': result['activeAssignments']}

    def inspect(self, provider, source):
        if provider != 'users': raise ValueError('clean-user service cannot inspect this provider')
        try: found = self.service.request('inspect', {'pool': source}, timeout=15)
        except ValueError as error:
            if str(error) == 'incompatible clean-user service response':
                raise isolation.Unavailable('clean-user service protocol mismatch; review the installed service version') from None
            raise isolation.Unavailable('clean-user account service unavailable; review local deployment status') from None
        except OSError:
            raise isolation.Unavailable('clean-user account service unavailable; review local deployment status') from None
        from queuekeeper import __version__
        if found.get('serviceVersion') != __version__:
            raise isolation.Unavailable('clean-user service version mismatch; review the installed service version')
        if not host.attempt_id(found.get('id')) or found.get('ownership') != 'managed' or found.get('enabled') is not True:
            raise isolation.Unavailable('clean-user pool is unavailable or disabled')
        return found

    @contextmanager
    def disposable(self, provider, source, identity):
        # Qualification lives entirely in the operator service's own journal. No lane may request it.
        found = self.service.request('qualify', {'pool': source, 'generation': identity}, timeout=300)
        if found.get('generation') != identity or found.get('retired') is not True:
            raise ValueError('clean-user qualification did not confirm retirement')
        measured = host.environment_contract(provider, found.get('contract'))
        class Qualified:
            def verify(self): return measured
        copy = Qualified()
        copy.identity = account_identity(found.get('account'), idle=True, fresh=True)
        yield copy

    def call(self, operation, attempt, timeout, *, extra=None, **options):
        # Only the host-owned attempt coordinates identify the request. The helper independently
        # authenticates the peer and checks these coordinates against its persisted assignment.
        fields = {key: attempt[key] for key in ('id', 'marker', 'name', 'parentId', 'profile', 'profileRevision',
                                                'lease', 'source', 'baselineId', 'identity')}
        fields.update(attemptRevision=attempt['revision'], ownerToken=attempt['owner']['token'])
        fields.update(extra or {})
        found = self.service.request(operation, fields, timeout=timeout, **options)
        if any(found.get(key) != attempt[key] for key in ('id', 'marker', 'name', 'baselineId')):
            raise ValueError('clean-user service replied for a different lease')
        return found

    def guarded(self, found, attempt, *, idle=False, fresh=False):
        identity = account_identity(found.get('account'), idle=idle, fresh=fresh)
        if attempt['identity'] not in (None, identity) or found.get('identity') != identity:
            raise ValueError('clean-user account incarnation changed')
        if found['account']['generation'] != attempt['baselineId']:
            raise ValueError('clean-user account has the wrong provisioning generation')
        return identity

    def create(self, attempt, *, timeout):
        found = self.call('claim', attempt, timeout)
        return self.guarded(found, attempt, idle=True, fresh=True)

    def observe(self, attempt, *, timeout):
        found = self.call('observe', attempt, timeout)
        if found.get('quiescent') is not True:
            raise ValueError('clean-user account has an outstanding lifecycle operation')
        if found.get('state') == 'absent':
            if found.get('identity') != attempt['identity'] or found.get('absenceVerified') is not True:
                raise ValueError('clean-user account absence is uncertain')
            return {'state': 'absent', 'quiescent': True, **{k: attempt[k] for k in ('identity', 'marker', 'name')}}
        identity = self.guarded(found, attempt)
        return {'state': 'running' if found['account']['processCount'] else 'stopped', 'quiescent': True,
                'identity': identity, 'marker': attempt['marker'], 'name': attempt['name']}

    def run_workload(self, attempt, workload, *, timeout, canceled, emit):
        found = self.call('run', attempt, timeout, extra={'workload': packed(workload)}, canceled=canceled, emit=emit)
        self.guarded(found, attempt)
        account = found['account']
        if (found.get('executionUID') != account['uid'] or found.get('executionGID') != account['gid']
                or found.get('executionGroups') != account['groups'] or found.get('workload') != workload.identity()
                or found.get('privateContext') is not True or found.get('credentialsAbsent') is not True
                or account.get('unused') is not False):
            raise ValueError('clean-user service did not establish execution under the assigned standard identity')
        return {'exitCode': found.get('exitCode')}

    def collect_workload(self, attempt, *, timeout):
        found = self.call('collect', attempt, timeout)
        self.guarded(found, attempt, idle=True)
        files = found.get('files')
        if not isinstance(files, dict) or files.keys() - set(execution.EXPORTS):
            raise ValueError('clean-user service returned unapproved evidence')
        try: files = {key: base64.b64decode(value, validate=True) for key, value in files.items()}
        except (TypeError, ValueError): raise ValueError('invalid clean-user evidence') from None
        if sum(map(len, files.values())) > execution.MAX_EXPORT: raise ValueError('clean-user evidence is too large')
        return {'attempt': found.get('id'), 'workload': found.get('workload'), 'files': files}

    def collect(self, attempt, *, timeout):
        found = self.call('collect', attempt, timeout)
        self.guarded(found, attempt, idle=True)
        return {'complete': True}

    def dispose(self, attempt, *, timeout):
        # The service repeats every guard immediately before retirement, under its own mutation fence.
        found = self.call('retire', attempt, timeout)
        if found.get('identity') != attempt['identity'] or found.get('absenceVerified') is not True:
            raise ValueError('clean-user service did not confirm retirement')

    def probe(self, attempt, *, timeout):
        found = self.call('probe', attempt, timeout)
        self.guarded(found, attempt, idle=True)
        return found.get('measured')


def available():
    # A private test namespace or guest is never permitted to contact the real account service.
    if os.getuid() == 0 or os.environ.get('HEAVY_SLOT_DIR') or not trusted_socket(SOCKET): return None
    return Provider(Service())
