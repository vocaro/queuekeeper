"""Data-only clean-user bootstrap for an independently dropped-privilege process.

A service launches its installed copy with the assigned UID, GID and supplementary
GIDs, an empty environment, no inherited descriptors and a private working directory.
It never executes this module in the supervisor or the administrative identity.
"""
import base64
import json
import os
from pathlib import Path
import pwd
import stat
import sys

from queuekeeper import isolated_execution as execution, isolation


def unpack(package):
    def tree(value):
        return execution.Tree(value['commit'], base64.b64decode(value['pack'], validate=True))
    identity = package['identity']
    request = isolation.addition(identity['isolation'])
    if request.kind != 'clean-user': raise ValueError('account runner requires clean-user isolation')
    workload = execution.Workload(tree(package['project']), tree(package['toolkit']),
        tuple(execution.Sibling(item['name'], tree(item['tree']), item['variable']) for item in package['siblings']),
        identity['lane'], request, tuple(identity['arguments']), identity['expect'])
    if workload.identity() != identity:
        raise ValueError('clean-user package identity differs')
    if sum(len(item.pack) for item in [workload.project, workload.toolkit, *(s.tree for s in workload.siblings)]) > execution.MAX_TREE:
        raise ValueError('clean-user package exceeds staging limit')
    return workload


def verify_process(account):
    # account_identity normally refuses the caller's UID on the supervisor. Here
    # compare the OS's actual identity directly to that already-validated record.
    uid, gid = account['uid'], account['gid']
    if (uid < 501 or os.getuid() != uid or os.geteuid() != uid or os.getgid() != gid or os.getegid() != gid
            or sorted(set(os.getgroups()) | {gid}) != account['groups']):
        raise ValueError('clean-user guest process has the wrong effective identity')
    actual = pwd.getpwuid(uid)
    home = Path(account['home'])
    info = home.lstat()
    if (actual.pw_name != account['name'] or actual.pw_dir != str(home) or info.st_uid != uid
            or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
            or (info.st_dev, info.st_ino) != (account['homeDevice'], account['homeInode'])):
        raise ValueError('clean-user guest process has the wrong private home')
    return home


def stage(package, account):
    home = verify_process(account)
    workload = unpack(package)
    directory = home / '.qk-run'
    directory.mkdir(mode=0o700)
    os.environ.clear()
    os.umask(0o077)
    environment = execution.stage(directory, workload)
    # The staged toolkit is the exact operator-selected tree. Reenter via that
    # copy so normal pin and receipt checks see the staged toolkit identity.
    (directory / 'input.json').write_text(json.dumps(package), encoding='utf-8')
    return directory, environment


def enter(directory, environment):
    code = '''import json,sys
from pathlib import Path
root=Path(sys.argv[1])
sys.path.insert(0,str(root/'toolkit'/'src/python'))
from queuekeeper import checkout
checkout.activate(root/'toolkit')
from queuekeeper_mac_desktop.clean_user_guest import unpack
from queuekeeper.isolated_execution import guest_main
package=json.loads((root/'input.json').read_text())
(root/'input.json').unlink()
raise SystemExit(guest_main(unpack(package),root))'''
    os.chdir(directory / 'project')
    os.execve(sys.executable, [sys.executable, '-I', '-c', code, str(directory)], environment)


def proof(account, *, report=True):
    verify_process(account)
    if set(os.environ) - {'HOME', 'PATH', 'LC_CTYPE'} or os.environ.get('HOME') != account['home']:
        raise ValueError('clean-user bootstrap inherited unexpected environment')
    if report: report_identity()


def report_identity():
    print(json.dumps({'uid': os.getuid(), 'gid': os.getgid(), 'groups': sorted(set(os.getgroups()) | {os.getgid()})}), flush=True)


def main():
    data = json.load(sys.stdin)
    proof(data['account'], report=False)
    directory, environment = stage(data['package'], data['account'])
    report_identity()
    enter(directory, environment)


def probe():
    import socket
    data = json.load(sys.stdin)
    account = data['account']
    proof(account)
    home = verify_process(account)
    # A private disposable write and explicit network bind refusal exercise the
    # user's real identity and the policy applied to the process by the service.
    path = home / '.qk-probe'
    with path.open('x') as stream: stream.write('synthetic')
    path.unlink()
    try:
        with socket.socket() as sock: sock.bind(('127.0.0.1', 0))
    except PermissionError: pass
    else: raise ValueError('clean-user probe did not establish network bind refusal')
    if data['network'] == 'none':
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock: sock.sendto(b'qk', ('127.0.0.1', 9))
        except PermissionError: return
        raise ValueError('clean-user probe did not establish network outbound refusal')
