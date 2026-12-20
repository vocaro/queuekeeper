"""Clean-user service lifecycle, to be installed only with a reviewed Mac account driver.

The deployment supplies a root-owned policy, lease reader, and OS driver. This module has
no installer, sudo path, or account-management shell interpreter. The driver must supply
fresh observations from Open Directory, the filesystem, macOS session/process state and
APFS/secure-token state. Its mutations must be fenced and bounded, including after crashes.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import sqlite3

from queuekeeper import __version__
from .clean_users import account_identity


class Lifecycle:
    """Private durable assignment ledger. Account names originate only here.

    `authorize` authenticates a peer against operator policy and the current host journal,
    returning a pool definition (generation, capacity and contract). `driver` implements the
    reviewed OS operations; it must never execute workload data before dropping privileges.
    """
    def __init__(self, directory, authorize, driver, version=__version__):
        self.directory = Path(directory)
        self.authorize, self.driver, self.version = authorize, driver, version
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS assignments (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS qualifications (generation TEXT PRIMARY KEY)')

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.directory / 'assignments.sqlite', timeout=10)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def save(db, record):
        db.execute('INSERT OR REPLACE INTO assignments VALUES (?, ?)', (record['id'], json.dumps(record)))

    @staticmethod
    def load(db, identifier):
        item = db.execute('SELECT data FROM assignments WHERE id = ?', (identifier,)).fetchone()
        return json.loads(item[0]) if item else None

    @contextmanager
    def fence(self, identifier):
        """A service process crash releases the fence, but never rolls back its durable intent."""
        with (self.directory / (identifier + '.lock')).open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    @staticmethod
    def coordinates(fields):
        from queuekeeper.offload_host import attempt_id
        keys = ('id', 'marker', 'name', 'parentId', 'lease', 'source', 'baselineId', 'profile', 'profileRevision')
        if not all(attempt_id(fields.get(key)) for key in ('id', 'marker', 'lease', 'baselineId')):
            raise ValueError('invalid clean-user lease coordinates')
        if fields.get('name') != 'qk-' + fields['id']:
            raise ValueError('invalid clean-user lease name')
        return {key: fields[key] for key in keys}

    def reply(self, record, **values):
        return {key: record[key] for key in ('id', 'marker', 'name', 'baselineId')} | values

    def current(self, record, *, idle=False, fresh=False):
        # An observation must check the exact directory UUID, UID, marker and home incarnation.
        found = self.driver.observe(record)
        if found.get('fenced') is not True: raise ValueError('account mutation remains outstanding')
        if found.get('absent') is True:
            if found.get('absenceVerified') is not True: raise ValueError('account absence uncertain')
            return None
        account = found.get('account')
        identity = account_identity(account, idle=idle, fresh=fresh)
        if (account['name'] != record['accountName'] or account['generation'] != record['baselineId']
                or found.get('marker') != record['marker'] or record['identity'] not in (None, identity)):
            raise ValueError('account no longer matches its private assignment')
        return account, identity

    def remember(self, record, **fields):
        record.update(fields)
        with self.transaction() as db: self.save(db, record)

    def request(self, peer, operation, fields, *, emit=None, timeout=60, canceled=None):
        # All external requests go through authorization, including read-only requests. The
        # policy checks the receiving Mac, registered pool generation and exact lease state.
        pool = self.authorize(peer, operation, fields)
        if operation == 'health':
            db = sqlite3.connect((self.directory / 'assignments.sqlite').as_uri() + '?mode=ro', uri=True)
            try:
                pending = db.execute('SELECT 1 FROM qualifications').fetchone() is not None
                active = sum(json.loads(row[0])['phase'] != 'retired' for row in db.execute('SELECT data FROM assignments'))
            finally:
                db.close()
            return {'serviceVersion': self.version, 'draining': self.authorize.draining(),
                    'qualificationPending': pending, 'activeAssignments': active}
        if operation == 'inspect':
            with self.transaction() as db:
                pending = db.execute('SELECT 1 FROM qualifications WHERE generation=?', (pool['generation'],)).fetchone()
            return {'id': pool['generation'], 'ownership': 'managed', 'enabled': pool['enabled'] and pending is None, 'serviceVersion': self.version}
        if operation == 'qualify':
            # A qualification has its own service-side durable record, never a fabricated QK lease.
            return self.qualify(pool, fields)
        coordinates = self.coordinates(fields)
        if pool['generation'] != coordinates['baselineId']:
            raise ValueError('clean-user generation changed')
        with self.fence(coordinates['id']):
            # The journal may have moved while this request waited for another operation.
            pool = self.authorize(peer, operation, fields)
            with self.transaction() as db:
                record = self.load(db, coordinates['id'])
                if record is None and operation == 'claim':
                    if not pool['enabled']: raise ValueError('clean-user pool is disabled')
                    if db.execute('SELECT 1 FROM qualifications WHERE generation=?', (pool['generation'],)).fetchone():
                        raise ValueError('clean-user qualification is outstanding')
                    active = [json.loads(row[0]) for row in db.execute('SELECT data FROM assignments')]
                    if sum(item['source'] == coordinates['source'] and item['phase'] != 'retired'
                           for item in active) >= pool['capacity']:
                        raise ValueError('clean-user pool is full or needs recovery')
                    record = dict(coordinates, accountName='qkuser_' + secrets.token_hex(12), identity=None,
                                  phase='provisioning', used=False, network=pool['contract']['network'])
                    self.save(db, record)
                    created = True
                else: created = False
            if record is None:
                if operation == 'observe' and fields['identity'] is None:
                    # No service intent was committed, hence no create was started.
                    return self.reply(coordinates, state='absent', quiescent=True, identity=None, absenceVerified=True)
                raise ValueError('unknown clean-user assignment')
            if any(record[key] != value for key, value in coordinates.items()) or fields['identity'] not in (None, record['identity']):
                raise ValueError('clean-user lease does not match the service assignment')
            if operation == 'claim':
                if not created: raise ValueError('clean-user assignment cannot be claimed twice')
                self.driver.provision(dict(record))
                account, identity = self.current(record, idle=True, fresh=True)
                self.remember(record, identity=identity, phase='assigned')
                return self.reply(record, account=account, identity=identity)
            if operation == 'observe':
                found = self.current(record)
                if found is None:
                    self.remember(record, phase='retired')
                    return self.reply(record, state='absent', quiescent=True, identity=fields['identity'], absenceVerified=True)
                account, identity = found
                if record['identity'] is None: self.remember(record, identity=identity)
                return self.reply(record, account=account, identity=identity, quiescent=True)
            if fields['identity'] != record['identity'] or not record['identity'] or record['phase'] == 'retired':
                raise ValueError('clean-user operation needs its exact live incarnation')
            if operation in ('run', 'probe'):
                if record['phase'] != 'assigned' or record['used']:
                    raise ValueError('clean-user identity has already been used')
                account, identity = self.current(record, idle=True, fresh=True)
                self.remember(record, phase='used', used=True)
                result = (self.driver.run(dict(record), fields['workload'], emit=emit, timeout=timeout, canceled=canceled) if operation == 'run'
                          else {'measured': self.driver.probe(dict(record), pool['contract'])})
                account, identity = self.current(record)
                return self.reply(record, **result, account=account, identity=identity)
            if operation == 'collect':
                # Stop/join the dedicated session first, never the owner's login session.
                self.current(record)
                self.driver.quiesce(dict(record))
                account, identity = self.current(record, idle=True)
                result = self.driver.collect(dict(record))
                self.remember(record, phase='collected')
                return self.reply(record, **result, account=account, identity=identity)
            if operation == 'retire':
                if record['phase'] != 'collected': raise ValueError('account evidence has not been collected')
                self.current(record, idle=True)
                self.remember(record, phase='retiring')
                self.driver.retire(dict(record))
                if self.current(record) is not None: raise ValueError('clean-user account remains present')
                self.remember(record, phase='retired')
                return self.reply(record, identity=record['identity'], absenceVerified=True)
            raise ValueError('unknown clean-user operation')

    def qualify(self, pool, fields):
        # The operator's driver must perform and journal its own disposable qualification.
        # It must independently prove identity, execution conditions and retirement before
        # returning. A deployment without a qualified driver cannot advertise readiness.
        if not pool['enabled'] or pool['generation'] != fields['generation']:
            raise ValueError('clean-user qualification generation changed')
        generation = pool['generation']
        with self.transaction() as db:
            active = [json.loads(row[0]) for row in db.execute('SELECT data FROM assignments')]
            if any(item['baselineId'] == generation and item['phase'] != 'retired' for item in active):
                raise ValueError('clean-user pool still has live assignments')
            db.execute('INSERT INTO qualifications VALUES (?)', (generation,))
        result = self.driver.qualify(pool)
        if result.get('retired') is not True or result.get('generation') != generation:
            raise ValueError('clean-user qualification retirement is unconfirmed')
        with self.transaction() as db: db.execute('DELETE FROM qualifications WHERE generation=?', (generation,))
        return result


class Authority:
    """Authorize the one configured supervisor UID against its registry and root policy.

    The service deployment must supply policy from its own root-owned configuration,
    never a request or project. The registry path and parent hardware identity are fixed
    in that policy. The workload UID is never a permitted caller.
    """
    STATES = {'claim': {'preparing'}, 'observe': {'preparing', 'ready', 'running', 'collecting', 'disposing'},
              'run': {'running'}, 'probe': {'ready'}, 'collect': {'collecting'}, 'retire': {'disposing'}}

    def __init__(self, supervisor_uid, parent, registry, pools, draining=lambda: False):
        self.uid, self.parent, self.registry, self.pools = supervisor_uid, parent, Path(registry), pools
        self.draining = draining

    def authenticate(self, peer):
        if peer != self.uid or peer < 501:
            raise ValueError('clean-user service caller is unauthorized')

    def __call__(self, peer, operation, fields):
        self.authenticate(peer)
        if operation == 'health': return None
        pool = self.pools.get(fields.get('pool' if operation in ('inspect', 'qualify') else 'source'))
        if pool is None: raise ValueError('unknown clean-user pool')
        if self.draining():
            if operation in ('claim', 'qualify'): raise ValueError('clean-user service is draining')
            if operation == 'inspect': return dict(pool, enabled=False)
        if operation in ('inspect', 'qualify'): return pool
        if operation not in self.STATES or fields.get('parentId') != self.parent:
            raise ValueError('invalid clean-user lease operation or parent')
        # The registry is owned by the authorized operator account. Never open a link
        # or read a request-controlled path within the privileged service.
        with os.fdopen(os.open(self.registry, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            import stat
            info = os.fstat(stream.fileno())
            if info.st_uid != self.uid or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 32 * 1024 * 1024:
                raise ValueError('clean-user registry is not trustworthy')
            data = json.load(stream)
        record = data.get('attempts', {}).get(fields.get('id'))
        if (data.get('parentId') != self.parent or not record or record.get('provider') != 'users'
                or record.get('state') not in self.STATES[operation] or not record.get('owner')
                or fields.get('attemptRevision') != record.get('revision')
                or fields.get('ownerToken') != record['owner'].get('token')
                or any(fields.get(key) != record.get(key) for key in Lifecycle.coordinates(fields) | {'identity': None})
                or record.get('contract') != pool['contract']):
            raise ValueError('clean-user lease is absent, stale or not authorized for this operation')
        return pool


def serve_connection(connection, lifecycle):
    """One authenticated request. The operator's service owns the listener and deadlines."""
    import select
    import struct
    from .clean_users import MAX_FRAME, VERSION, peer_uid

    def frame(value):
        data = json.dumps({'version': VERSION, **value}).encode()
        if len(data) > MAX_FRAME: raise ValueError('clean-user response exceeds limit')
        connection.sendall(struct.pack('!I', len(data)) + data)

    try:
        peer = peer_uid(connection)
        lifecycle.authorize.authenticate(peer)
        with connection.makefile('rb') as stream:
            raw = stream.read(4)
            if len(raw) != 4: raise ValueError('incomplete clean-user request')
            size = struct.unpack('!I', raw)[0]
            if not 0 < size <= MAX_FRAME: raise ValueError('invalid clean-user request size')
            fields = json.loads(stream.read(size))
        if not isinstance(fields, dict) or fields.pop('version', None) != VERSION:
            raise ValueError('incompatible clean-user request')
        operation = fields.pop('operation', None)
        timeout = fields.pop('timeoutSeconds', None)
        if type(timeout) not in (int, float) or not 0 < timeout <= 86400:
            raise ValueError('invalid clean-user operation deadline')
        # A request may carry only lease coordinates and the data-only package. It may
        # never choose an account record, executable, working directory or retirement path.
        keys = set() if operation == 'health' else {'pool'} if operation == 'inspect' else {'pool', 'generation'} if operation == 'qualify' else {
            'id', 'marker', 'name', 'parentId', 'profile', 'profileRevision', 'lease', 'source', 'baselineId', 'identity',
            'attemptRevision', 'ownerToken'}
        if operation == 'run': keys.add('workload')
        if set(fields) != keys: raise ValueError('invalid clean-user request fields')
        result = lifecycle.request(peer, operation, fields, timeout=timeout,
            canceled=lambda: bool(select.select([connection], [], [], 0)[0]),
            emit=lambda event: frame({'event': event}))
        frame({'ok': True, 'result': result})
    except Exception:
        # The caller receives no privileged exception text, account paths or credentials.
        try: frame({'ok': False})
        except OSError: pass


def serve_installed():
    """Entry point for a separately reviewed, operator-installed system service.

    No Queuekeeper command installs or starts it. All settings are read from a
    fixed root-owned policy. The listener is never started from a project checkout.
    """
    from concurrent.futures import ThreadPoolExecutor
    import socket
    import stat
    from .clean_user_mac import MacDriver, trusted_directory
    from .clean_users import SOCKET, HOMES
    from .clean_user_deployment import deployment_fence, no_granting_acl, record_socket, trusted_parent, validate_policy

    if os.geteuid() != 0: raise ValueError('clean-user service needs an approved system installation')
    policy = Path('/Library/Preferences/org.queuekeeper.clean-users.json')
    trusted_directory(policy.parent)
    with os.fdopen(os.open(policy, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            raise ValueError('clean-user policy is not root-controlled')
        settings = json.load(stream)
    directory = Path('/private/var/db/queuekeeper-clean-users')
    ledger = directory / 'ledger'
    driver_state = directory / 'native'
    for path in (ledger, driver_state):
        trusted_directory(path)
        if path.stat().st_mode & 0o077: raise ValueError('clean-user ledger must be private')
        no_granting_acl(path)
    trusted_directory(HOMES)
    no_granting_acl(HOMES)
    from queuekeeper.offload_host import hardware_id
    parent = hardware_id()
    validate_policy(settings, parent)
    from .clean_user_deployment import receipt, validate_installed
    approved = receipt()
    validate_installed(approved)
    if type(settings['supervisorUID']) is not int or settings['supervisorUID'] < 501 or settings['uidMin'] <= settings['supervisorUID'] <= settings['uidMax']:
        raise ValueError('supervisor UID must be outside the clean-user UID range')
    driver = MacDriver(driver_state, uid_min=settings['uidMin'], uid_max=settings['uidMax'], toolkit=settings['toolkit'])
    from queuekeeper.offload_host import attempt_id, environment_contract, environment_label
    pools = settings['pools']
    for source, pool in pools.items():
        if (not environment_label(source) or not attempt_id(pool['generation']) or type(pool['capacity']) is not int
                or not 0 < pool['capacity'] <= 32 or type(pool['enabled']) is not bool):
            raise ValueError('invalid clean-user operator pool policy')
        environment_contract('users', pool['contract'])
    if len({pool['generation'] for pool in pools.values()}) != len(pools):
        raise ValueError('clean-user pool generations must be unique')
    authority = Authority(settings['supervisorUID'], parent, settings['registry'], pools,
                          draining=lambda: (directory / 'draining').exists())
    lifecycle = Lifecycle(ledger, authority, driver, version=approved['version'])
    trusted_directory(SOCKET.parent)
    trusted_parent(SOCKET)
    # An existing socket is never unlinked at startup. Recover an interrupted
    # service using the reviewed operator procedure before rebinding it.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=8) as workers:
        listener.bind(str(SOCKET))
        os.chown(SOCKET, 0, settings['supervisorGroup'])
        os.chmod(SOCKET, 0o660)
        record_socket(approved)
        listener.listen(8)
        from threading import BoundedSemaphore
        available = BoundedSemaphore(8)

        def handle(connection):
            try:
                with connection:
                    connection.settimeout(30)
                    with deployment_fence(directory, exclusive=False):
                        serve_connection(connection, lifecycle)
            finally: available.release()

        while True:
            connection, _ = listener.accept()
            if not available.acquire(blocking=False):
                connection.close()
                continue
            workers.submit(handle, connection)


def verify_retired_installed():
    """Independently confirm every retained native intent is absent before deployment removal."""
    from .clean_user_deployment import POLICY, STATE, receipt, validate_installed
    from .clean_user_mac import MacDriver

    if os.geteuid() != 0:
        raise ValueError('native retirement verification requires the installed service identity')
    approved = receipt()
    validate_installed(approved)
    settings = json.loads(POLICY.read_bytes())
    directory = STATE / 'native'
    driver = MacDriver(directory, uid_min=settings['uidMin'], uid_max=settings['uidMax'], toolkit=settings['toolkit'])
    for path in directory.iterdir():
        if path.name == 'native.lock':
            continue
        if not path.name.startswith('qkuser_') or path.suffix != '.json':
            raise ValueError('unrecognized native journal entry')
        plan = json.loads(path.read_bytes())
        record = {'accountName': path.stem, 'marker': plan['marker'], 'baselineId': plan['generation']}
        observed = driver.observe(record)
        if any(observed.get(field) is not True for field in ('fenced', 'absent', 'absenceVerified')):
            raise ValueError('native account retirement is not confirmed')
