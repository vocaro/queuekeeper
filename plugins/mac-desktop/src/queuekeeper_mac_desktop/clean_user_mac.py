"""Native operations for the explicitly installed, disposable clean-user pilot.

Construction is restricted to an operator-provisioned root-owned installation. There
is no CLI entry, installer, privilege escalation, interactive login or credential store.
The automated suite does not instantiate this driver against a real Mac.
"""
from contextlib import contextmanager
import base64
import fcntl
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from queuekeeper import isolated_execution as execution
from .clean_users import HOMES, account_identity


def command(*words, check=True):
    result = subprocess.run(words, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'C'},
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    if check and result.returncode: raise ValueError('native account command refused: ' + Path(words[0]).name)
    return result


def trusted_directory(path):
    for directory in (path, *path.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('clean-user service directory is not root-controlled')


class MacDriver:
    def __init__(self, directory, *, uid_min, uid_max, toolkit):
        if os.geteuid() != 0 or not 60000 <= uid_min <= uid_max < 2**31:
            raise ValueError('native clean-user driver needs an approved root service and dedicated UID range')
        self.directory, self.toolkit = Path(directory), Path(toolkit)
        self.uid_min, self.uid_max = uid_min, uid_max
        for path in (self.directory, HOMES, self.toolkit, Path(sys.executable).resolve().parent): trusted_directory(path)
        executable = Path(sys.executable).resolve().stat()
        if executable.st_uid != 0 or executable.st_mode & 0o022:
            raise ValueError('clean-user service Python must be root-controlled')
        # The service runs installed trusted code only. Explicit qualification is required
        # before a Mac can be offered. Do not allow managed/bootstrap-token hosts in this pilot.
        enrolled = command('/usr/bin/profiles', 'status', '-type', 'enrollment').stdout.decode()
        if 'Enrolled via DEP: No' not in enrolled or 'MDM enrollment: No' not in enrolled:
            raise ValueError('clean-user pilot requires a confirmed unmanaged disposable Mac')

    @contextmanager
    def mutation(self):
        with (self.directory / 'native.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def plan_path(self, record):
        name = record['accountName']
        if not re.fullmatch(r'qkuser_[0-9a-f]{24}', name): raise ValueError('invalid generated account name')
        return self.directory / (name + '.json')

    def plan(self, record):
        try: found = json.loads(self.plan_path(record).read_text())
        except FileNotFoundError: return None
        if found['marker'] != record['marker'] or found['generation'] != record['baselineId']:
            raise ValueError('native account intent differs from the service assignment')
        return found

    def save(self, record, plan):
        path = self.plan_path(record)
        with tempfile.NamedTemporaryFile(dir=self.directory, mode='w', delete=False) as stream:
            try:
                json.dump(plan, stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, path)
                execution.sync_directory(self.directory)
            finally:
                if os.path.exists(stream.name): os.unlink(stream.name)

    def directory_record(self, name):
        found = command('/usr/bin/dscl', '-plist', '.', '-read', '/Users/' + name, check=False)
        if found.returncode:
            # Treat only a successful full directory enumeration that excludes the
            # name as absence. A directory service error is never evidence of absence.
            names = command('/usr/bin/dscl', '.', '-list', '/Users').stdout.decode().splitlines()
            if name not in names: return None
            raise ValueError('cannot read the expected local account')
        data = plistlib.loads(found.stdout)
        return {key.rsplit(':', 1)[-1]: value for key, value in data.items()}

    def uid_names(self, uid):
        names = set()
        for node in ('.', '/Search'):
            rows = command('/usr/bin/dscl', node, '-list', '/Users', 'UniqueID').stdout.decode().splitlines()
            names.update(name for row in rows for name, value in [row.rsplit(None, 1)] if int(value) == uid)
        try: names.add(pwd.getpwuid(uid).pw_name)
        except KeyError: pass
        return sorted(names)

    def uuid_names(self, identity):
        names = set()
        for node in ('.', '/Search'):
            rows = command('/usr/bin/dscl', node, '-list', '/Users', 'GeneratedUID').stdout.decode().splitlines()
            names.update(row.rsplit(None, 1)[0] for row in rows if row.split()[-1].upper() == identity)
        return sorted(names)

    def process_count(self, uid):
        rows = command('/bin/ps', '-axo', 'uid=,pid=').stdout.decode().splitlines()
        return sum(int(row.split()[0]) == uid for row in rows if row.strip())

    def logged_in(self, name, uid):
        rows = command('/usr/bin/who').stdout.decode().splitlines()
        if any(row.split()[0] == name for row in rows if row.strip()): return True
        for domain in ('gui', 'user'):
            found = command('/bin/launchctl', 'print', f'{domain}/{uid}', check=False)
            if found.returncode == 0: return True
            if b'Could not find domain' not in found.stderr: raise ValueError('cannot confirm account session absence')
        return False

    def provision(self, record):
        with self.mutation():
            if self.plan(record) is not None: raise ValueError('native create already has a durable intent')
            name = record['accountName']
            home = HOMES / name
            reserved = {json.loads(path.read_text())['uid'] for path in self.directory.glob('qkuser_*.json')}
            uid = next((candidate for candidate in range(self.uid_min, self.uid_max + 1)
                        if candidate not in reserved and not self.uid_names(candidate)), None)
            if uid is None or self.directory_record(name) or home.exists() or home.is_symlink():
                raise ValueError('no unused native account identity is available')
            plan = {'uid': uid, 'uuid': str(uuid.uuid4()).upper(), 'generation': record['baselineId'],
                    'marker': record['marker'], 'retiring': False}
            self.save(record, plan)
            # A partial record stays in the ledger and is never leased; no password or
            # administrator credential is set. Disabled authentication prevents login.
            attributes = {'GeneratedUID': plan['uuid'], 'UniqueID': str(uid), 'PrimaryGroupID': '20',
                          'NFSHomeDirectory': str(home), 'UserShell': '/usr/bin/false', 'RealName': name,
                          'IsHidden': '1', 'AuthenticationAuthority': ';DisabledUser;'}
            for key, value in attributes.items():
                command('/usr/bin/dscl', '.', '-create', '/Users/' + name, key, value)
            command('/usr/bin/dscl', '.', '-append', '/Users/' + name, 'AuthenticationAuthority', ';DisabledTags;SecureToken')
            command('/usr/bin/dscl', '.', '-create', '/Users/' + name, 'Password', '*')
            home.mkdir(mode=0o700)
            info = home.lstat()
            plan.update(homeDevice=info.st_dev, homeInode=info.st_ino)
            self.save(record, plan)
            os.chown(home, uid, 20)
            observed = self.observe(record)
            account_identity(observed['account'], idle=True, fresh=True)

    def observe(self, record):
        name, plan = record['accountName'], self.plan(record)
        if plan is None: return {'fenced': True, 'absent': True, 'absenceVerified': True}
        home = HOMES / name
        data = self.directory_record(name)
        uid = plan['uid']
        if data is None:
            if (self.uid_names(uid) or self.uuid_names(plan['uuid']) or self.process_count(uid) or home.exists() or home.is_symlink()
                    or self.logged_in(name, uid)):
                raise ValueError('native account is only partially absent')
            return {'fenced': True, 'absent': True, 'absenceVerified': True}
        expected = {'GeneratedUID': plan['uuid'], 'UniqueID': str(uid), 'PrimaryGroupID': '20',
                    'NFSHomeDirectory': str(home), 'UserShell': '/usr/bin/false', 'RecordName': name, 'IsHidden': '1'}
        if any(data.get(key) != [value] for key, value in expected.items()):
            raise ValueError('native directory identity changed or provisioning is incomplete')
        auth = data.get('AuthenticationAuthority', [])
        if ';DisabledUser;' not in auth or ';DisabledTags;SecureToken' not in auth or data.get('Password') != ['*']:
            raise ValueError('native account authentication is unexpected')
        groups = sorted(set(map(int, command('/usr/bin/id', '-G', name).stdout.split())))
        token = command('/usr/sbin/sysadminctl', '-secureTokenStatus', name, check=False)
        status = (token.stdout + token.stderr).decode()
        if f'Secure token is DISABLED for user {name}' not in status:
            raise ValueError('secure token absence could not be confirmed')
        users = command('/usr/sbin/diskutil', 'apfs', 'listUsers', '/').stdout.decode()
        if 'Local Open Directory User' not in users or plan['uuid'].lower() in users.lower():
            raise ValueError('APFS volume ownership absence could not be confirmed')
        filevault = command('/usr/bin/fdesetup', 'status').stdout.decode()
        if 'FileVault is On.' in filevault:
            unlocked = command('/usr/bin/fdesetup', 'list', '-extended').stdout.decode()
            if plan['uuid'].lower() in unlocked.lower() or name in unlocked:
                raise ValueError('native account is a FileVault unlock user')
        elif 'FileVault is Off.' not in filevault:
            raise ValueError('cannot confirm FileVault state')
        info = home.lstat()
        account = {'name': name, 'uuid': plan['uuid'], 'uid': uid, 'gid': 20, 'groups': [20],
                   'directoryGroups': groups, 'home': str(home), 'homeDevice': info.st_dev,
                   'homeInode': info.st_ino, 'generation': plan['generation'], 'homeOwner': info.st_uid,
                   'homeSafe': stat.S_ISDIR(info.st_mode) and info.st_gid == 20 and not info.st_mode & 0o077 and
                       (info.st_dev, info.st_ino) == (plan.get('homeDevice'), plan.get('homeInode')),
                   'uniqueUID': self.uid_names(uid) == [name] and self.uuid_names(plan['uuid']) == [name], 'localAccount': True, 'admin': 80 in groups,
                   'secureToken': False, 'volumeOwner': False, 'protected': False,
                   'loggedIn': self.logged_in(name, uid), 'processCount': self.process_count(uid),
                   'unused': not record['used'] and stat.S_ISDIR(info.st_mode) and not any(home.iterdir())}
        return {'fenced': True, 'account': account, 'marker': plan['marker']}

    def checked(self, record, idle=False):
        account = self.observe(record).get('account')
        identity = account_identity(account, idle=idle)
        if record['identity'] != identity: raise ValueError('native account incarnation changed')
        return account

    def private_home(self, account):
        home = HOMES / account['name']
        info = home.lstat()
        if ((info.st_dev, info.st_ino, info.st_uid) != (account['homeDevice'], account['homeInode'], account['uid'])
                or not stat.S_ISDIR(info.st_mode) or os.path.ismount(home) or not shutil.rmtree.avoids_symlink_attacks):
            raise ValueError('native home changed or cannot be removed safely')
        def unreadable(error): raise error
        for root, directories, files in os.walk(home, followlinks=False, onerror=unreadable):
            for name in directories + files:
                path = Path(root) / name
                item = path.lstat()
                if item.st_uid != account['uid']:
                    raise ValueError('native home contains data belonging to another identity')
                if stat.S_ISDIR(item.st_mode) and (item.st_dev != info.st_dev or os.path.ismount(path)):
                    raise ValueError('native home contains an unexpected mount')
        return home

    def retire(self, record):
        with self.mutation():
            account = self.checked(record, idle=True)
            self.private_home(account)
            plan = self.plan(record)
            plan['retiring'] = True
            self.save(record, plan)
            # sysadminctl retains Apple's own deletion checks. Keep home deletion separate
            # so we can match the private inode, and never follow a path supplied by a lane.
            self.checked(record, idle=True)
            command('/usr/sbin/sysadminctl', '-deleteUser', account['name'], '-keepHome')
            if self.directory_record(account['name']) is not None or self.uid_names(account['uid']) or self.uuid_names(account['uuid']):
                raise ValueError('native directory account remains')
            if self.process_count(account['uid']) or self.logged_in(account['name'], account['uid']):
                raise ValueError('cannot safely remove the private home')
            shutil.rmtree(self.private_home(account))
            execution.sync_directory(HOMES)
            if self.observe(record).get('absent') is not True: raise ValueError('native retirement is unconfirmed')

    def quiesce(self, record):
        # Never signal processes merely by a reused UID or PID. The bounded runner
        # stops its own child. Any surviving service or descendant keeps this lease held.
        self.checked(record, idle=True)

    def collect(self, record):
        account = self.checked(record, idle=True)
        plan = self.plan(record)
        identity = plan.get('workload')
        files = {}
        if identity:
            private = Path(account['home']) / '.qk-run'
            lane = execution.safe_path(identity['lane'])
            if lane.name != str(lane): raise ValueError('invalid clean-user evidence lane')
            location = private / 'project/.build/queuekeeper' / lane
            files = execution.collect_files(location, root=Path(account['home']))
        return {'workload': identity, 'files': {key: base64.b64encode(value).decode() for key, value in files.items()}}

    def launch(self, account, program, payload, *, network, timeout, canceled=None, emit=None):
        if network not in ('none', 'outbound'): raise ValueError('unknown clean-user network policy')
        profile = '(version 1) (allow default) ' + ('(deny network*)' if network == 'none' else
                                                   '(deny network-bind network-inbound)')
        code = 'import sys; sys.path[:0]=sys.argv[1:3]; ' + program
        words = ['/usr/bin/sandbox-exec', '-p', profile, sys.executable, '-I', '-c', code,
                 str(self.toolkit / 'src/python'), str(self.toolkit / 'plugins/mac-desktop/src')]
        with tempfile.TemporaryFile() as stream:
            stream.write(json.dumps(payload).encode())
            stream.seek(0)
            process = subprocess.Popen(words, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=account['home'], env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': account['home']},
                user=account['uid'], group=20, extra_groups=[20], close_fds=True, start_new_session=True)
            proof, output, deadline = bytearray(), 0, time.monotonic() + timeout
            verified = False
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ, 'stdout')
                    selector.register(process.stderr, selectors.EVENT_READ, 'stderr')
                    while selector.get_map():
                        if canceled and canceled(): raise InterruptedError('clean-user client disconnected')
                        if time.monotonic() >= deadline: raise TimeoutError('clean-user job deadline')
                        for key, _ in selector.select(0.2):
                            data = os.read(key.fileobj.fileno(), 65536)
                            if not data:
                                selector.unregister(key.fileobj)
                                continue
                            output += len(data)
                            if output > execution.MAX_EXPORT: raise ValueError('clean-user output exceeded limit')
                            if key.data == 'stdout' and not verified:
                                proof.extend(data)
                                if b'\n' not in proof:
                                    if len(proof) > 2048: raise ValueError('clean-user process proof is missing')
                                    continue
                                line, _, data = proof.partition(b'\n')
                                measured = json.loads(line)
                                if measured != {'uid': account['uid'], 'gid': 20, 'groups': [20]}:
                                    raise ValueError('clean-user process identity is wrong')
                                verified = True
                            if emit and data: emit({'stream': key.data, 'text': data.decode(errors='replace')})
                    status = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                if not verified: raise ValueError('clean-user process did not confirm its identity')
                return status
            finally:
                if process.poll() is None:
                    process.terminate()
                    try: process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                process.stdout.close()
                process.stderr.close()

    def run(self, record, package, *, emit, timeout, canceled):
        account = self.checked(record, idle=True)
        plan = self.plan(record)
        lane = execution.safe_path(package['identity']['lane'])
        if lane.name != str(lane): raise ValueError('invalid clean-user workload lane')
        plan['workload'] = package['identity']
        self.save(record, plan)
        code = 'from queuekeeper_mac_desktop.clean_user_guest import main; main()'
        status = self.launch(account, code, {'account': account, 'package': package}, network=record['network'],
                             timeout=timeout, canceled=canceled, emit=emit)
        return {'exitCode': status, 'executionUID': account['uid'], 'executionGID': 20, 'executionGroups': [20],
                'privateContext': True, 'credentialsAbsent': True, 'workload': package['identity']}

    def probe(self, record, contract):
        measured = {'version': 1, 'runnerProtocol': 1, 'gui': False, 'network': contract['network'],
                    'os': 'macos-' + command('/usr/bin/sw_vers', '-productVersion').stdout.decode().strip(),
                    'toolchain': 'python-' + '.'.join(map(str, sys.version_info[:3]))}
        if measured != contract: raise ValueError('native clean-user contract changed')
        account = self.checked(record, idle=True)
        code = 'from queuekeeper_mac_desktop.clean_user_guest import probe; probe()'
        if self.launch(account, code, {'account': account, 'network': contract['network']}, network=contract['network'], timeout=30):
            raise ValueError('native clean-user probe failed')
        return {'identity': record['identity'], 'runnerIdentity': record['marker'], 'contract': contract,
                'toolVersion': 'clean-user-1', 'standardUser': True, 'noHostShares': True,
                'networkEnforced': True, 'privacyVerified': True}

    def qualify(self, pool):
        # Qualification is a separate durable service-owned transaction, never a QK
        # workload reservation. A failed or interrupted qualification blocks the next one.
        generation = pool['generation']
        path = self.directory / ('qualification-' + generation + '.json')
        with self.mutation():
            if path.exists(): raise ValueError('native qualification requires operator reconciliation')
            record = {'accountName': 'qkuser_' + secrets.token_hex(12), 'marker': secrets.token_hex(16),
                      'baselineId': generation, 'identity': None, 'used': False}
            with path.open('x') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            execution.sync_directory(self.directory)
        self.provision(record)
        account = self.observe(record)['account']
        record['identity'] = account_identity(account, idle=True, fresh=True)
        self.probe(record, pool['contract'])
        self.retire(record)
        path.unlink()
        execution.sync_directory(self.directory)
        return {'generation': generation, 'contract': pool['contract'], 'account': account, 'retired': True}
