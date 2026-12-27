"""Explicit installation of a committed toolchain plan on the receiving Mac."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile


LIMIT = 5400
TRANSFER_LIMIT = 16 * 1024 * 1024


def script_bytes(root, plan):
    from . import git_state

    scripts = {}
    for step in plan['steps']:
        if step.get('provider') != 'script':
            continue
        path = step['script']
        result = subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', step['scriptBlob']],
                                capture_output=True, stdin=subprocess.DEVNULL, env=git_state.environment(),
                                timeout=git_state.GIT_TIMEOUT)
        if result.returncode or hashlib.sha256(result.stdout).hexdigest() != step['scriptSHA256']:
            raise ValueError(f"Committed script does not match the reviewed plan: {path}")
        scripts[path] = base64.b64encode(result.stdout).decode('ascii')
    return scripts


def extract(archive, target):
    """Install regular files, directories, and symbolic links that lead to something in the archive, as in a macOS
    framework. Refuse any other kind and any path that leaves target."""
    links = {}

    def destination(name):
        relative = PurePosixPath(name)
        if relative.is_absolute() or '..' in relative.parts or not relative.parts or '\\' in name:
            raise ValueError(f"Unsafe archive member: {name}")
        return target.joinpath(*relative.parts)

    def copy(name, source, mode):
        path = destination(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as output:
            shutil.copyfileobj(source, output)
        path.chmod(0o755 if mode & 0o111 else 0o644)

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as package:
            for member in package.infolist():
                mode = member.external_attr >> 16
                if mode & 0o170000 == 0o120000:
                    links[destination(member.filename)] = package.read(member).decode()
                    continue
                if mode & 0o170000 not in (0, 0o100000, 0o040000):
                    raise ValueError(f"Unsafe archive member: {member.filename}")
                if member.is_dir():
                    destination(member.filename).mkdir(parents=True, exist_ok=True)
                else:
                    with package.open(member) as source:
                        copy(member.filename, source, mode)
    else:
        with tarfile.open(archive) as package:
            for member in package:
                if member.isdir():
                    destination(member.name).mkdir(parents=True, exist_ok=True)
                elif member.issym():
                    links[destination(member.name)] = member.linkname
                elif member.isfile():
                    with package.extractfile(member) as source:
                        copy(member.name, source, member.mode)
                else:
                    raise ValueError(f"Unsafe archive member: {member.name}")
    # Last, and none beneath another, so that nothing is written through one.
    for path, leads_to in links.items():
        if links.keys() & set(path.parents):
            raise ValueError(f"Unsafe archive member: {path.relative_to(target)} is beneath a link")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(leads_to)
    inside = target.resolve()
    for path, leads_to in links.items():
        try: led = path.resolve(strict=True)
        except (OSError, RuntimeError): led = None
        if led is None or inside not in led.parents or PurePosixPath(leads_to).is_absolute():
            raise ValueError(f"Unsafe archive member: {path.relative_to(target)} is a link to {leads_to}")


def download(step):
    """Stage on the destination volume; publish only a fully checked archive."""
    target = Path(step['directory']).expanduser()
    if target.exists() or target.is_symlink():
        raise ValueError(f"Destination already exists: {target}. The owner must inspect it before retrying")
    if target.parent.resolve() != target.parent:
        raise ValueError(f"Destination parent is not a canonical directory: {target.parent}")
    with tempfile.TemporaryDirectory(prefix='.qk-download-', dir=target.parent) as temporary:
        directory = Path(temporary)
        archive = directory / 'archive'
        digest = hashlib.sha256()
        with urllib.request.urlopen(step['url'], timeout=30) as response, archive.open('xb') as saved:
            if not response.geturl().startswith('https://'):
                raise ValueError('Download redirected away from HTTPS')
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                saved.write(chunk)
        if digest.hexdigest() != step['sha256'].lower():
            raise ValueError('Download SHA-256 does not match the reviewed plan')
        payload = directory / 'payload'
        payload.mkdir()
        extract(archive, payload)
        # macOS atomic no-replace rename, including an empty directory at the destination.
        import ctypes
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        if rename(os.fsencode(payload), os.fsencode(target), 4) != 0:
            raise OSError(ctypes.get_errno(), f"Could not publish {target}")


def execute_provider(step, env, scripts):
    if step['provider'] == 'download':
        download(step)
        return
    argv = list(step['argv'])
    with tempfile.TemporaryDirectory(prefix='qk-toolchain-script-') as temporary:
        cwd = Path.home()
        if step['provider'] == 'script':
            data = base64.b64decode(scripts[step['script']], validate=True)
            if hashlib.sha256(data).hexdigest() != step['scriptSHA256']:
                raise ValueError(f"Script does not match the reviewed plan: {step['script']}")
            cwd = Path(temporary)
            path = cwd / step['script']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o700)
        argv[0] = os.path.expanduser(argv[0])
        subprocess.run(argv, cwd=cwd, env=env,
                       stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr, check=True, timeout=LIMIT)


def execute(plan, scripts, env, *, toolchains, safety, provider=execute_provider, approved=False):
    """Run under the receiver's exclusive admission. Fresh verification is the retry record. approved: the operator
    accepts steps that upgrade installed packages or whose effects cannot be known."""
    result = {}
    snapshot, before = safety.discover(plan, env), None
    for step in plan['steps']:
        label, name = step['label'], step['tool']
        entry = plan['toolchains'][label]
        configured = toolchains.environment({label: entry}, env)
        tools = result.setdefault(label, {})
        verify = step['verify']
        reading = toolchains.check_tool(verify, configured)
        if reading['verdict'] == 'ok':
            tools[name] = {**reading, 'action': 'already verified'}
            continue
        blocked = [dependency for dependency in step.get('after', []) if tools[dependency]['verdict'] != 'ok']
        if blocked:
            tools[name] = {**reading, 'action': 'blocked', 'detail': ', '.join(blocked)}
            continue
        if not step.get('provider'):
            tools[name] = {**reading, 'action': 'owner', 'detail': 'No installer declared'}
            continue
        conflicts = safety.conflicts(snapshot, step)
        if conflicts:
            tools[name] = {**reading, 'action': 'refused', 'detail': '; '.join(conflicts)}
            continue
        if step.get('needs'):
            tools[name] = {**reading, 'action': 'owner', 'detail': ', '.join(step['needs']), 'step': step}
            continue
        asked = safety.approval(snapshot, step, env)
        if asked and not approved:
            tools[name] = {**reading, 'action': 'refused',
                           'detail': f"{safety.explain(asked)}. Review it, then repeat with {safety.APPROVE}"}
            continue
        packages = [*asked['dependents'], *(each['name'] for each in asked['upgrades'])] if asked else []
        if before is None or not set(packages) <= set(before['asked']):
            before = safety.state(snapshot, env, toolchains.verify_each, packages)
        failure = None
        try:
            provider(step, safety.homebrew(configured), scripts)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
            failure = str(error)
        reading = toolchains.check_tool(verify, configured)
        tools[name] = {**reading, 'action': 'installed' if failure is None and reading['verdict'] == 'ok' else 'failed'}
        if reading['verdict'] == 'wrong version' and step['provider'] in ('brew', 'brew-cask'):
            tools[name]['detail'] = (f"Homebrew's {step['package']} is not the version wanted, or another comes first on "
                                     "the toolchain's paths")
        if failure:
            tools[name]['detail'] = failure
            tools[name]['verdict'] = 'unverified'
        after = safety.state(snapshot, env, toolchains.verify_each, before['asked'])
        upgraded = safety.changed(before, after)
        if upgraded:
            tools[name]['upgraded'] = upgraded
        broken = safety.broken(before, after)
        if broken:
            return {'passed': False, 'toolchains': result, 'broken': broken, 'upgraded': upgraded,
                    'error': f"Installing {label}/{name} broke {', '.join(each['name'] for each in broken)}. Nothing "
                             'further was installed. Repair it on that Mac before you repeat setup'}
        before = after
    final = toolchains.verify_each(plan['toolchains'], env)
    for label, tools in result.items():
        for name, action in tools.items():
            if action['action'] in ('installed', 'already verified'):
                tools[name] = {**final[label][name], 'action': action['action']}
    return {'passed': toolchains.passed(result), 'toolchains': result}


def install(root, host, names, revision, *, json_output=False, approved=False, kept=None):
    """Install the toolchains names as project root has landed them at revision, and return the exit status. kept, a
    dict, receives the report."""
    from . import remote, toolchain_plan, toolchain_safety, toolchains

    if not names:
        raise ValueError('Name the toolchain to install with --toolchain LABEL; use --plan to review')
    plan = toolchain_plan.build(root, host, names, revision)
    destination = sys.stderr if json_output else sys.stdout
    for line in toolchain_plan.lines(plan):
        print(line, file=destination, flush=True)
    source = Path(__file__).read_text()
    request = {'modules': {'toolchains': Path(toolchains.__file__).read_text(),
                           'toolchain_safety': Path(toolchain_safety.__file__).read_text(),
                           'toolchain_install': source},
               'request': {'plan': toolchain_plan.for_target(plan), 'scripts': script_bytes(root, plan),
                           'approved': approved}}
    data = json.dumps(request)
    if len(data.encode()) > TRANSFER_LIMIT:
        raise ValueError('Toolchain installation request is too large')
    receiver_source = source[:source.rindex("\nif __name__ == '__main__':")] + '\nreceiver()\n'
    command = remote.host_command(receiver_source, '')
    retry = shlex.join(['qk', 'remote', 'setup', *[word for name in names for word in ('--toolchain', name)],
                        '--host', host, '--rev', plan['revision'], *([toolchain_safety.APPROVE] if approved else [])])
    try:
        completed = remote.ssh(host, command, input=data, capture_output=True, text=True, timeout=2 * LIMIT + 120)
        if completed.stderr:
            print(completed.stderr, file=sys.stderr, end='')
        if completed.returncode:
            raise ValueError(f'Receiver exited {completed.returncode}')
        result = json.loads(remote.last_line(completed.stdout))
        if not isinstance(result, dict) or not isinstance(result.get('passed'), bool):
            raise ValueError('Receiver returned an incomplete installation result')
        if result['passed'] and (not toolchains.complete(plan['toolchains'], result.get('toolchains'))
                                 or not toolchains.passed(result['toolchains'])):
            raise ValueError('Receiver did not verify every tool in the reviewed plan')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = {'passed': False, 'error': f'Installation outcome unknown: {error}'}
    report = {'schemaVersion': 1, 'project': plan['project'], 'host': host, 'revision': plan['revision'],
              'source': plan['source'], **result}
    if report.get('broken'):
        report['pause'] = shlex.join(['qk', 'farm', 'pause', remote.called(host)])
    if not report['passed']:
        report['retry'] = retry
    if kept is not None: kept.update(report)
    if json_output:
        print(json.dumps(report))
    else:
        for label, tools in report.get('toolchains', {}).items():
            for name, reading in tools.items():
                print(f"{label}: {name}: {reading['verdict']} ({reading['action']}) {reading.get('detail', '')}".rstrip())
                if reading.get('upgraded'):
                    print(f"  upgraded: {toolchain_safety.changes(reading['upgraded'])}")
                if 'step' in reading:
                    step = reading['step']
                    if step['provider'] == 'script':
                        print(f"  Owner, on {host}, from the project at {plan['revision']}: {shlex.join(step['argv'])}")
                    elif 'argv' in step:
                        print(f"  Owner, on {host}: {shlex.join(step['argv'])}")
                    else:
                        print(f"  Owner, on {host}: download {step['url']} (SHA-256 {step['sha256']}) into {step['directory']}")
        if report.get('error'):
            print(report['error'], file=sys.stderr)
        for lost in report.get('broken', []):
            versions = f", version {lost['from']} before, {lost['to'] or 'none'} now" if lost['from'] else ''
            print(f"  {lost['name']}: {lost['verdict']}{versions}", file=sys.stderr)
        if 'pause' in report:
            print(f"To keep work off that Mac until it is repaired: {report['pause']}", file=sys.stderr)
        if not report['passed']:
            print(f'Recheck and resume: {retry}', file=sys.stderr)
    return 0 if report['passed'] else 1


def receiver():
    """Receive a bounded private payload, then use the receiving toolkit's normal admission."""
    data = sys.stdin.buffer.read(TRANSFER_LIMIT + 1)
    if len(data) > TRANSFER_LIMIT:
        raise ValueError('Toolchain installation request is too large')
    request = json.loads(data)
    with tempfile.TemporaryDirectory(prefix='qk-toolchain-install-') as temporary:
        stage = Path(temporary)
        for name in ('toolchains', 'toolchain_install', 'toolchain_safety'):
            (stage / f'{name}.py').write_text(request['modules'][name])
        payload = stage / 'request.json'
        payload.write_text(json.dumps(request['request']))
        result = stage / 'result.json'
        checkout = Path(os.environ.get('QUEUEKEEPER_CHECKOUTS_DIR', str(Path.home() / 'Development'))) / 'queuekeeper'
        if not checkout.is_absolute():
            raise ValueError('Queuekeeper checkouts directory must be absolute')
        command = [sys.executable, str(checkout / 'bin/qk'), '--project', str(checkout), 'admit', '--here', '--exclusive',
                   '--time-limit', str(LIMIT), '--', sys.executable, str(stage / 'toolchain_install.py'), str(payload), str(result)]
        completed = subprocess.run(command, cwd=checkout, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr)
        if not result.is_file() or completed.returncode:
            print(json.dumps({'passed': False, 'error': f'Receiver installation admission exited {completed.returncode}; recheck before retrying'}))
            return
        print(result.read_text())


if __name__ == '__main__':
    import toolchains
    import toolchain_safety

    request = json.loads(Path(sys.argv[1]).read_text())
    report = execute(request['plan'], request['scripts'], os.environ, toolchains=toolchains, safety=toolchain_safety,
                     approved=request['approved'])
    actual = toolchains.verify_each(request['plan']['toolchains'], os.environ)
    toolchains.keep(request['plan']['project'], request['plan']['revision'], actual, declarations=request['plan']['toolchains'])
    Path(sys.argv[2]).write_text(json.dumps(report))
