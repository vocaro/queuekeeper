"""Explicit local deployment of the clean-user service (no project configuration).

Run this file with an independently trusted Python using -I -S. The archive is
signed as a whole with a distributor/operator key; the key fingerprint is an
explicit input to approval. No signing key is discovered by this program.
"""
import argparse
from contextlib import closing, contextmanager
import fcntl
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
import sqlite3
import secrets
import socket
import zipfile

ROOT_UID = 0
LABEL = 'org.queuekeeper.clean-users'
INSTALL = Path('/Library/QueuekeeperCleanUsers')
POLICY = Path('/Library/Preferences') / (LABEL + '.json')
PLIST = Path('/Library/LaunchDaemons') / (LABEL + '.plist')
STATE = Path('/private/var/db/queuekeeper-clean-users')
SOCKET = Path('/Library/PrivilegedHelperTools') / (LABEL + '.sock')
PYTHON = INSTALL / 'runtime/bin/python3'
TOOLKIT = INSTALL / 'toolkit'
ENTRY = INSTALL / 'service.py'
BOOTSTRAP = '''import sys
if sys.version_info < (3, 14):
    raise SystemExit("clean-user service requires Python 3.14 or newer")
sys.path[:0] = ["/Library/QueuekeeperCleanUsers/toolkit/src/python",
                "/Library/QueuekeeperCleanUsers/toolkit/plugins/mac-desktop/src"]
from queuekeeper_mac_desktop.clean_user_service import serve_installed, verify_retired_installed
if sys.argv[1:] == ["--verify-retired"]:
    verify_retired_installed()
elif not sys.argv[1:]:
    serve_installed()
else:
    raise SystemExit("unknown service invocation")
'''


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate_policy(policy, parent):
    keys = {'parentId', 'supervisorUID', 'supervisorGroup', 'registry', 'toolkit', 'uidMin', 'uidMax', 'pools'}
    if not isinstance(policy, dict) or set(policy) != keys or policy['parentId'] != parent or not parent:
        raise ValueError('invalid policy or wrong physical parent')
    uid, group, low, high = (policy[k] for k in ('supervisorUID', 'supervisorGroup', 'uidMin', 'uidMax'))
    if (any(type(n) is not int for n in (uid, group, low, high)) or not 60000 <= low <= high < 2**31
            or not 501 <= uid < 60000 or not 0 < group < 2**31 or policy['toolkit'] != str(TOOLKIT)):
        raise ValueError('invalid supervisor, UID range or toolkit')
    registry = Path(policy['registry'])
    if not registry.is_absolute() or '..' in registry.parts or registry.name != 'environments.json':
        raise ValueError('invalid supervisor registry path')
    pools = policy['pools']
    if not isinstance(pools, dict) or not pools:
        raise ValueError('policy needs at least one explicit pool')
    generations = set()
    label = lambda value: isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}', value)
    for name, pool in pools.items():
        if (not label(name) or not isinstance(pool, dict) or set(pool) != {'enabled', 'generation', 'capacity', 'contract'}
                or type(pool['enabled']) is not bool or type(pool['capacity']) is not int or not 0 < pool['capacity'] <= 32
                or not isinstance(pool['generation'], str) or not re.fullmatch(r'[0-9a-f]{32}', pool['generation'])
                or pool['generation'] in generations):
            raise ValueError('invalid or duplicate pool policy')
        generations.add(pool['generation'])
        contract = pool['contract']
        if (not isinstance(contract, dict) or set(contract) != {'version', 'os', 'toolchain', 'runnerProtocol', 'network', 'gui'}
                or type(contract['version']) is not int or contract['version'] != 1
                or type(contract['runnerProtocol']) is not int or contract['runnerProtocol'] != 1
                or not label(contract['os']) or not label(contract['toolchain'])
                or contract['network'] != 'none' or contract['gui'] is not False):
            raise ValueError('invalid local CLI contract')
    return policy


def service_definition():
    return plistlib.dumps({'Label': LABEL, 'ProgramArguments': [str(PYTHON), '-I', '-S', '-B', str(ENTRY)],
                           'RunAtLoad': True, 'UserName': 'root', 'GroupName': 'wheel',
                           'WorkingDirectory': '/', 'Umask': 0o077,
                           'EnvironmentVariables': {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}})


def files(directory):
    for path in sorted(directory.rglob('*')):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'package input must be a regular file: {path}')
        yield path


def stage(checkout, runtime, output):
    """Deterministic archive of a reviewed checkout and supplied relocatable runtime."""
    checkout, runtime = Path(checkout), Path(runtime)
    entries = {'service.py': (BOOTSTRAP.encode(), 0o644), 'service.plist': (service_definition(), 0o644)}
    for source in ('src/python/queuekeeper', 'plugins/mac-desktop/src/queuekeeper_mac_desktop'):
        for path in files(checkout / source):
            if '__pycache__' not in path.parts and path.suffix != '.pyc':
                entries['toolkit/' + str(path.relative_to(checkout))] = (path.read_bytes(), 0o644)
    for path in files(runtime):
        if '__pycache__' not in path.parts and path.suffix != '.pyc':
            entries['runtime/' + str(path.relative_to(runtime))] = (path.read_bytes(), 0o755 if path.stat().st_mode & 0o111 else 0o644)
    entries['toolkit/pyproject.toml'] = ((checkout / 'pyproject.toml').read_bytes(), 0o644)
    if 'runtime/bin/python3' not in entries or entries['runtime/bin/python3'][1] != 0o755:
        raise ValueError('supply a relocatable Python 3.14 runtime with bin/python3 executable')
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED) as package:
        for name, (data, mode) in sorted(entries.items()):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            package.writestr(info, data)


def unpack(archive, target=None, *, resume=False):
    """Inspect or extract only regular files, with validated fixed relative paths."""
    manifest = {}
    with zipfile.ZipFile(archive) as package:
        for info in package.infolist():
            name = info.filename
            path = Path(name)
            mode = info.external_attr >> 16
            if (name in manifest or path.is_absolute() or '..' in path.parts or str(path) != name
                    or not (name in ('service.py', 'service.plist') or name.startswith(('runtime/', 'toolkit/')))
                    or mode not in (stat.S_IFREG | 0o644, stat.S_IFREG | 0o755)):
                raise ValueError('unexpected package path or file mode')
            data = package.read(info)
            manifest[name] = {'sha256': digest(data), 'mode': mode & 0o777}
            if target is not None:
                destination = target / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                if resume and os.path.lexists(destination):
                    existing = destination.lstat()
                    if existing.st_uid != ROOT_UID or (stat.S_IFMT(existing.st_mode) | stat.S_IMODE(existing.st_mode)) != mode or destination.read_bytes() != data:
                        raise ValueError('partial package has an unexpected file')
                else:
                    with destination.open('xb') as stream:
                        stream.write(data)
                    destination.chmod(mode & 0o777)
    if (manifest.get('service.py', {}).get('sha256') != digest(BOOTSTRAP.encode())
            or manifest.get('service.plist', {}).get('sha256') != digest(service_definition()) or not {
        'runtime/bin/python3', 'toolkit/src/python/queuekeeper/__init__.py',
        'toolkit/plugins/mac-desktop/src/queuekeeper_mac_desktop/clean_user_service.py'} <= manifest.keys()):
        raise ValueError('package lacks the fixed service, runtime or toolkit')
    return manifest


def package_version(archive):
    with zipfile.ZipFile(archive) as package:
        return tomllib.loads(package.read('toolkit/pyproject.toml').decode())['project']['version']


def system(*words):
    return subprocess.run(words, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120, check=True).stdout


def require_removable_accounts():
    """Refuse a new installation where the service could create accounts but never delete them (#573)."""
    version = system('/usr/bin/sw_vers', '-productVersion').decode().strip()
    if int(version.split('.')[0]) >= 27:
        raise ValueError(f'clean users are not supported on macOS {version}: Queuekeeper cannot delete the accounts it '
                         'creates there. Use a clean-vm profile instead')


def hardware():
    result = system('/usr/sbin/ioreg', '-rd1', '-c', 'IOPlatformExpertDevice').decode()
    match = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]+)"', result)
    if not match:
        raise ValueError('cannot read physical host identity')
    return match[1].upper()


def review(archive, signature, key, fingerprint, policy_data, *, parent, verify=system, replaces=None):
    """Review immutable snapshots of all inputs; verify before inspecting signed code."""
    if digest(key.read_bytes()) != fingerprint:
        raise ValueError('signing public key fingerprint differs from explicit trust pin')
    verify('/usr/bin/openssl', 'dgst', '-sha256', '-verify', str(key), '-signature', str(signature), str(archive))
    policy = validate_policy(json.loads(policy_data), parent)
    manifest = unpack(archive)
    plan = {'action': 'replace' if replaces else 'install', 'host': parent, 'artifactSHA256': digest(archive.read_bytes()), 'signatureSHA256': digest(signature.read_bytes()),
            'signerSHA256': fingerprint, 'policy': policy, 'service': plistlib.loads(service_definition()),
            'files': manifest, 'version': package_version(archive), 'paths': [str(p) for p in (INSTALL, POLICY, PLIST, STATE, SOCKET)]}
    if replaces is not None:
        plan['replaces'] = replaces
    return plan | {'planId': digest(canonical(plan))}


def no_granting_acl(path):
    """Reject extended ACL grants in addition to ordinary ownership and mode bits."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_link_np.argtypes = (ctypes.c_char_p, ctypes.c_int)
    libc.acl_get_link_np.restype = ctypes.c_void_p
    libc.acl_valid.argtypes = (ctypes.c_void_p,)
    libc.acl_get_entry.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
    libc.acl_get_tag_type.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
    libc.acl_free.argtypes = (ctypes.c_void_p,)
    acl = libc.acl_get_link_np(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        # Darwin may report ENOENT for an object without an extended ACL.
        # Require the object itself still to exist; other errors are unknown.
        if ctypes.get_errno() == errno.ENOENT and os.path.lexists(path):
            return
        raise ValueError(f'cannot confirm deployment ACL: {path}')
    try:
        if libc.acl_valid(acl) != 0:
            raise ValueError(f'invalid deployment ACL: {path}')
        entry, selector = ctypes.c_void_p(), 0  # ACL_FIRST_ENTRY
        while libc.acl_get_entry(acl, selector, ctypes.byref(entry)) == 0:
            tag = ctypes.c_int()
            if libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0 or tag.value != 2:  # ACL_EXTENDED_DENY
                raise ValueError(f'deployment ACL grants access: {path}')
            selector = -1  # ACL_NEXT_ENTRY
        if ctypes.get_errno() != errno.EINVAL:
            raise ValueError(f'cannot enumerate deployment ACL: {path}')
    finally:
        libc.acl_free(acl)


def trusted_parent(path):
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise ValueError(f'untrusted deployment directory: {parent}')
        no_granting_acl(parent)


def private_write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def deployment_fence(state, *, exclusive):
    with os.fdopen(os.open(state / 'deployment.lock', os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o077:
            raise ValueError('deployment fence is not trusted')
        no_granting_acl(state / 'deployment.lock')
        fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        yield


def validate_installed(plan, *, partial=False):
    for path in (INSTALL, POLICY, PLIST, STATE):
        trusted_parent(path)
        if partial and path != STATE and not os.path.lexists(path):
            continue
        info = path.lstat()
        if info.st_uid != ROOT_UID or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError(f'untrusted installed component: {path}')
        no_granting_acl(path)
        if path == POLICY and stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('installed policy is not private')
    directories = {INSTALL / directory for name in plan['files'] for directory in Path(name).parents}
    for directory in ((INSTALL, *[p for p in INSTALL.rglob('*') if p.is_dir()]) if INSTALL.exists() else ()):
        info = directory.lstat()
        if directory not in directories or not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise ValueError('untrusted or unexpected installed code directory')
        no_granting_acl(directory)
    installed = {}
    for path in files(INSTALL):
        info = path.lstat()
        if info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise ValueError('untrusted installed code')
        no_granting_acl(path)
        installed[str(path.relative_to(INSTALL))] = {'sha256': digest(path.read_bytes()), 'mode': info.st_mode & 0o777}
    if (any(plan['files'].get(name) != value for name, value in installed.items())
            or not partial and installed != plan['files']):
        raise ValueError('installed package differs from its approved receipt')
    for path, data in ((POLICY, canonical(plan['policy'])), (PLIST, service_definition())):
        if (not partial or os.path.lexists(path)) and path.read_bytes() != data:
            raise ValueError('installed policy or service differs from its approved receipt')


def receipt():
    path = STATE / 'deployment.json'
    trusted_parent(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o077:
        raise ValueError('deployment receipt is not private')
    no_granting_acl(path)
    value = json.loads(path.read_bytes())
    if value['host'] != hardware() or digest(canonical({k: v for k, v in value.items() if k != 'planId'})) != value['planId']:
        raise ValueError('deployment receipt is stale or damaged')
    return value


def drained(state, policy):
    """Require all service and supervisor intents to have reached confirmed retirement."""
    for name in ('ledger', 'native', 'homes'):
        path = state / name
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise ValueError('untrusted service state directory')
        no_granting_acl(path)
    database = state / 'ledger/assignments.sqlite'
    info = database.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
        raise ValueError('untrusted service journal file')
    no_granting_acl(database)
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT 1 FROM qualifications').fetchone():
            raise ValueError('qualification is outstanding')
        assignments = [json.loads(row[0]) for row in db.execute('SELECT data FROM assignments')]
    if any(item['phase'] != 'retired' for item in assignments):
        raise ValueError('assignments remain active or need recovery')
    if any((state / 'homes').iterdir()) or any((state / 'native').glob('qualification-*.json')):
        raise ValueError('native resources require recovery')
    # The registry is controlled by the supervisor, never a project. An absent
    # registry may reflect a partial installation; require independent reconciliation.
    with os.fdopen(os.open(policy['registry'], os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != policy['supervisorUID'] or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 32 * 1024 * 1024:
            raise ValueError('supervisor journal cannot be trusted')
        registry = json.load(stream)
    if registry.get('parentId') != policy['parentId'] or any(
            item.get('provider') == 'users' and item.get('state') != 'released' for item in registry.get('attempts', {}).values()):
        raise ValueError('supervisor attempts remain active or quarantined')
    if any(item.get('provider') == 'users' for item in registry['registrations']):
        raise ValueError('unregister drained clean-user profiles before removal')


def lifecycle_record(name, approved):
    path = STATE / name
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o077:
        raise ValueError('untrusted lifecycle record')
    no_granting_acl(path)
    value = json.loads(path.read_bytes())
    if (value.get('action') != 'remove' or value.get('deployment') != approved['planId']
            or value.get('host') != approved['host'] or value.get('paths') != approved['paths']
            or digest(canonical({k: v for k, v in value.items() if k != 'planId'})) != value.get('planId')):
        raise ValueError('lifecycle record differs from the approved deployment')
    return value


def lifecycle_plan(action):
    approved = receipt()
    if action == 'remove':
        for name in ('removed.json', 'removing.json'):
            if (STATE / name).exists():
                return lifecycle_record(name, approved)
    validate_installed(approved)
    plan = {'action': action, 'host': approved['host'], 'deployment': approved['planId'],
            'paths': approved['paths'], 'draining': (STATE / 'draining').exists()}
    return plan | {'planId': digest(canonical(plan))}


def socket_identity():
    trusted_parent(SOCKET)
    info = SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) != 0o660:
        raise ValueError('unexpected service socket')
    no_granting_acl(SOCKET)
    return {'device': info.st_dev, 'inode': info.st_ino, 'group': info.st_gid}


def record_socket(approved):
    identity = socket_identity()
    if identity['group'] != approved['policy']['supervisorGroup']:
        raise ValueError('service socket group differs from approved policy')
    private_write(STATE / 'socket.json', canonical({'deployment': approved['planId'], 'identity': identity}))


def remove_stopped_socket(approved):
    path = STATE / 'socket.json'
    if os.path.lexists(SOCKET):
        if not path.exists():
            raise ValueError('socket has no deployment-owned identity record')
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o077:
            raise ValueError('untrusted socket identity record')
        no_granting_acl(path)
        expected = json.loads(path.read_bytes())
        identity = socket_identity()
        if expected != {'deployment': approved['planId'], 'identity': identity}:
            raise ValueError('socket does not match the installed service incarnation')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(2)
            if connection.connect_ex(str(SOCKET)) != errno.ECONNREFUSED:
                raise ValueError('service socket could still have a listener')
        if socket_identity() != identity:
            raise ValueError('service socket changed during recovery')
        SOCKET.unlink()
    if path.exists():
        path.rename(STATE / ('socket-evidence-' + secrets.token_hex(16) + '.json'))


def stop_service(approved):
    if launch_state() == 'loaded':
        system('/bin/launchctl', 'bootout', 'system/' + LABEL)
    if launch_state() != 'stopped':
        raise ValueError('launchd service is not confirmed stopped')
    remove_stopped_socket(approved)


def lifecycle(action, approval):
    if os.geteuid() != ROOT_UID:
        raise ValueError('lifecycle apply requires an approved administrator')
    with deployment_fence(STATE, exclusive=True):
        plan = lifecycle_plan(action)
        if plan['planId'] != approval:
            raise ValueError('lifecycle approval is stale')
        if action == 'remove' and (STATE / 'removed.json').exists():
            if any(os.path.lexists(path) for path in (INSTALL, POLICY, PLIST, SOCKET)):
                raise ValueError('unexpected resources after recorded removal')
            return
        approved = receipt()
        if action == 'remove' and (STATE / 'removing.json').exists():
            remove_files(approved, plan)
            return
        marker = STATE / 'draining'
        if action in ('drain', 'recover'):
            if not marker.exists():
                private_write(marker, b'drain\n')
            if action == 'recover':
                # A stopped helper may leave a socket and active native intents.
                # Rebind only the known service; leave all attempts charged for doctor repair.
                stop_service(approved)
                system('/bin/launchctl', 'bootstrap', 'system', str(PLIST))
            return
        if not marker.exists():
            raise ValueError('drain the service first')
        if action == 'resume':
            if launch_state() == 'stopped':
                if os.path.lexists(SOCKET):
                    raise ValueError('stale socket needs reviewed recovery')
                system('/bin/launchctl', 'bootstrap', 'system', str(PLIST))
            marker.unlink()
            return
        drained(STATE, approved['policy'])
        system(str(PYTHON), '-I', '-S', '-B', str(ENTRY), '--verify-retired')
        # The service checks the same fence for each request. Stop accepting work
        # before removing its socket, and require launchctl to confirm bootout.
        stop_service(approved)
        if action == 'remove':
            private_write(STATE / 'removing.json', canonical(plan))
            remove_files(approved, plan)
        # State, history and reserved UID records are deliberately retained.


def remove_files(approved, plan):
    if launch_state() != 'stopped' or os.path.lexists(SOCKET):
        raise ValueError('service is not confirmed stopped for removal')
    validate_installed(approved, partial=True)
    for path in (PLIST, POLICY):
        path.unlink(missing_ok=True)
    if INSTALL.exists():
        shutil.rmtree(INSTALL)
    private_write(STATE / 'removed.json', canonical(plan))
    (STATE / 'removing.json').unlink()


def launch_state():
    try:
        system('/bin/launchctl', 'print', 'system/' + LABEL)
        return 'loaded'
    except subprocess.CalledProcessError as error:
        if error.returncode == 113 and b'Could not find service' in error.stderr:
            return 'stopped'
        raise ValueError('cannot confirm launchd service state') from error


def install(archive, plan):
    """Install a reviewed artifact, retaining prior account records on replacement."""
    if os.geteuid() != ROOT_UID:
        raise ValueError('apply requires an explicitly approved administrator')
    previous = None
    if os.path.lexists(STATE / 'deployment.json'):
        previous = receipt()
        if previous == plan and not (STATE / 'removed.json').exists():
            with deployment_fence(STATE, exclusive=True):
                if launch_state() == 'loaded':
                    validate_installed(plan)
                    if not (STATE / 'draining').exists():
                        return
                elif not os.path.lexists(SOCKET):
                    if (not (STATE / 'draining').exists() and not (STATE / 'removing.json').exists()
                            and all(not any((STATE / name).iterdir()) for name in ('ledger', 'native', 'homes'))):
                        validate_installed(plan, partial=True)
                        write_installation(archive, plan, resume=True)
                        return
                raise ValueError('existing service needs explicit recovery or resume')
    if previous is not None:
        if not (STATE / 'removed.json').exists() or plan.get('replaces') != previous['planId']:
            raise ValueError('existing deployment must be drained and removed before replacement')
        lifecycle_record('removed.json', previous)
        if any(plan['policy'][key] != previous['policy'][key] for key in ('parentId', 'supervisorUID', 'supervisorGroup', 'registry', 'uidMin', 'uidMax')):
            raise ValueError('replacement must preserve the verified native identity range and supervisor')
        if {pool['generation'] for pool in plan['policy']['pools'].values()} & {pool['generation'] for pool in previous['policy']['pools'].values()}:
            raise ValueError('replacement needs new pool generations and explicit qualification')
        with deployment_fence(STATE, exclusive=True):
            drained(STATE, previous['policy'])
            install_files(archive, plan, previous=previous)
        return
    if plan.get('replaces') is not None:
        raise ValueError('replacement receipt is missing')
    install_files(archive, plan)


def install_files(archive, plan, *, previous=None):
    os.umask(0o022)
    if not SOCKET.parent.exists():
        trusted_parent(SOCKET.parent)
        SOCKET.parent.mkdir(mode=0o755)
    for path in (INSTALL, POLICY, PLIST, SOCKET, *((STATE,) if previous is None else ())):
        trusted_parent(path)
        if os.path.lexists(path):
            raise ValueError(f'deployment collision or previous partial setup: {path}')
    if launch_state() != 'stopped':
        raise ValueError('launchd label already exists')
    if previous is None:
        STATE.mkdir(mode=0o755)
        for name, mode in (('ledger', 0o700), ('native', 0o700), ('homes', 0o711)):
            (STATE / name).mkdir(mode=mode)
        (STATE / 'deployment.lock').touch(mode=0o600)
    else:
        history = STATE / previous['planId']
        history.mkdir(mode=0o700)
        for name in ('deployment.json', 'removed.json', 'draining'):
            (STATE / name).rename(history / name)
    private_write(STATE / 'deployment.json', canonical(plan))
    write_installation(archive, plan)


def write_installation(archive, plan, *, resume=False):
    os.umask(0o022)
    INSTALL.mkdir(mode=0o755, exist_ok=resume)
    unpack(archive, INSTALL, resume=resume)
    for path, data, mode in ((POLICY, canonical(plan['policy']), 0o600), (PLIST, service_definition(), 0o644)):
        if resume and os.path.lexists(path):
            continue  # already validated against the receipt
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), 'wb') as stream:
            stream.write(data)
    validate_installed(plan)
    system('/bin/launchctl', 'bootstrap', 'system', str(PLIST))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    inspect = commands.add_parser('inspect')
    inspect.add_argument('archive', type=Path)
    commands.add_parser('status')
    policy = commands.add_parser('policy')
    policy.add_argument('--supervisor-uid', type=int, required=True)
    policy.add_argument('--supervisor-group', type=int, required=True)
    policy.add_argument('--registry', required=True)
    policy.add_argument('--uid-min', type=int, required=True)
    policy.add_argument('--uid-max', type=int, required=True)
    policy.add_argument('--pool', required=True)
    policy.add_argument('--capacity', type=int, default=1)
    policy.add_argument('--os', required=True)
    policy.add_argument('--toolchain', required=True)
    build = commands.add_parser('stage')
    for name in ('checkout', 'runtime', 'output'):
        build.add_argument(name, type=Path)
    for action in ('plan', 'apply'):
        command = commands.add_parser(action)
        for name in ('archive', 'signature', 'key', 'policy'):
            command.add_argument(name, type=Path)
        command.add_argument('--signer-sha256', required=True)
        command.add_argument('--replaces', help='previous removed deployment plan ID')
        if action == 'apply':
            command.add_argument('--approve', required=True)
    for action in ('drain', 'disable', 'resume', 'recover', 'remove'):
        command = commands.add_parser(action)
        command.add_argument('--approve')
    args = parser.parse_args()
    if args.command in ('drain', 'disable', 'resume', 'recover', 'remove'):
        if args.approve:
            lifecycle(args.command, args.approve)
        else:
            print(json.dumps(lifecycle_plan(args.command), indent=2))
        return
    if args.command == 'inspect':
        print(json.dumps({'version': package_version(args.archive), 'files': unpack(args.archive)}, indent=2))
        return
    if args.command == 'status':
        try:
            approved = receipt()
            if (STATE / 'removed.json').exists():
                lifecycle_record('removed.json', approved)
                if any(os.path.lexists(path) for path in (INSTALL, POLICY, PLIST, SOCKET)):
                    raise ValueError('unexpected resources after recorded removal')
                result = {'state': 'removed', 'next': 'retain the journal'}
            else:
                validate_installed(approved)
                result = {'state': 'draining' if (STATE / 'draining').exists() else launch_state(),
                          'version': approved['version'], 'next': 'inspect registration with qk doctor --check-only'}
        except (OSError, ValueError, KeyError) as error:
            result = {'state': 'unverified', 'next': 'review deployment plan or recover partial installation', 'reason': str(error)}
        print(json.dumps(result, indent=2))
        return
    if args.command in ('policy', 'plan', 'apply'):
        require_removable_accounts()
    if args.command == 'policy':
        parent = hardware()
        settings = {'parentId': parent, 'supervisorUID': args.supervisor_uid, 'supervisorGroup': args.supervisor_group,
                    'registry': args.registry, 'toolkit': str(TOOLKIT), 'uidMin': args.uid_min, 'uidMax': args.uid_max,
                    'pools': {args.pool: {'enabled': True, 'generation': secrets.token_hex(16), 'capacity': args.capacity,
                                         'contract': {'version': 1, 'runnerProtocol': 1, 'os': args.os,
                                                      'toolchain': args.toolchain, 'network': 'none', 'gui': False}}}}
        print(json.dumps(validate_policy(settings, parent), indent=2))
        return
    if args.command == 'stage':
        stage(args.checkout, args.runtime, args.output)
        return
    # All verification, approval and unpacking use these private snapshots. The caller
    # cannot swap an artifact or key between checking it and privileged extraction.
    with tempfile.TemporaryDirectory(dir='/private/tmp') as directory:
        root = Path(directory)
        for name in ('archive', 'signature', 'key', 'policy'):
            shutil.copyfile(getattr(args, name), root / name)
        plan = review(root / 'archive', root / 'signature', root / 'key', args.signer_sha256,
                      (root / 'policy').read_bytes(), parent=hardware(), replaces=args.replaces)
        if args.command == 'plan':
            print(json.dumps(plan, indent=2))
        else:
            if args.approve != plan['planId']:
                raise ValueError('approval is stale or does not match the reviewed plan')
            install(root / 'archive', plan)


if __name__ == '__main__':
    main()
