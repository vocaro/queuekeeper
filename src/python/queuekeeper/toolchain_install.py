"""Explicit installation of a committed toolchain plan on the receiving Mac."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile


LIMIT = 5400
# For everything that one setup fetches before it takes the Mac. No other work waits for it.
FETCH_LIMIT = 5400
TRANSFER_LIMIT = 16 * 1024 * 1024
# The receiver can ask for this only before fetching. Never replay an install after a lost reply.
NEEDS_ADMISSION = {'needsAdmissionToolkit': True}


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


def free_destination(step):
    target = Path(step['directory']).expanduser()
    if target.exists() or target.is_symlink():
        raise ValueError(f"Destination already exists: {target}. The owner must inspect it before retrying")
    if target.parent.resolve() != target.parent:
        raise ValueError(f"Destination parent is not a canonical directory: {target.parent}")
    return target


def check_digest(archive, step):
    with archive.open('rb') as saved:
        if hashlib.file_digest(saved, 'sha256').hexdigest() != step['sha256'].lower():
            raise ValueError('Download SHA-256 does not match the reviewed plan')


def stage_download(step, deadline):
    """Fetch and check the archive in a private folder on the destination volume, which the caller removes."""
    directory = Path(tempfile.mkdtemp(prefix='.qk-download-', dir=free_destination(step).parent))
    try:
        archive = directory / 'archive'
        with urllib.request.urlopen(step['url'], timeout=30) as response, archive.open('xb') as saved:
            if not response.geturl().startswith('https://'):
                raise ValueError('Download redirected away from HTTPS')
            # read1 returns what has come, so that a slow server cannot outlast the deadline within one read.
            while chunk := response.read1(1024 * 1024):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"The time limit for fetching passed during the download of {step['url']}")
                saved.write(chunk)
        check_digest(archive, step)
        return directory
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def publish(step, directory):
    """Install what stage_download left in directory: only a fully checked archive, and never over anything."""
    target = free_destination(step)
    check_digest(directory / 'archive', step)
    payload = directory / 'payload'
    payload.mkdir()
    extract(directory / 'archive', payload)
    # macOS atomic no-replace rename, including an empty directory at the destination.
    import ctypes
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    if rename(os.fsencode(payload), os.fsencode(target), 4) != 0:
        raise OSError(ctypes.get_errno(), f"Could not publish {target}")


def download(step):
    directory = stage_download(step, time.monotonic() + LIMIT)
    try: publish(step, directory)
    finally: shutil.rmtree(directory, ignore_errors=True)


def run_fetch(argv, env, deadline):
    """Run a command that only downloads, and stop it with every process it started at the deadline."""
    argv = [os.path.expanduser(argv[0]), *argv[1:]]
    with subprocess.Popen(argv, cwd=Path.home(), env=env, stdin=subprocess.DEVNULL, stdout=sys.stderr,
                          stderr=sys.stderr, start_new_session=True) as process:
        try: status = process.wait(max(0, deadline - time.monotonic()))
        except BaseException:
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            raise
    if status: raise subprocess.CalledProcessError(status, argv)


def fetches(step):
    """Whether setup can fetch what this step installs before it takes the Mac."""
    return step.get('provider') in ('brew', 'brew-cask', 'download') or 'fetch' in step


def fetch_step(step, env, safety, deadline, early):
    """Fetch what step installs, and install nothing: {'staged': folder} for a download, {'files': the paths in
    Homebrew's cache, or None where it cannot say} for Homebrew, {} for a command. early says that a tool named in
    `after` is not installed yet: a step that cannot be fetched without it is {'deferred': why}, and fetches when it
    installs."""
    if step['provider'] == 'download':
        parent = Path(step['directory']).expanduser().parent
        if early and not parent.is_dir(): return {'deferred': f"{parent} does not exist yet"}
        return {'staged': str(stage_download(step, deadline))}
    if step['provider'] == 'command':
        try: run_fetch(step['fetch'], env, deadline)
        except (FileNotFoundError, subprocess.CalledProcessError) as error:
            if early: return {'deferred': str(error)}
            raise
        return {}
    try: selections = safety.downloads(step, env)
    except ValueError as error:
        if early: return {'deferred': str(error)}
        selections = None
    whole = ['--cask'] if step['provider'] == 'brew-cask' else ['--formula', '--deps']
    for names in [[*whole, step['package']]] if selections is None else selections:
        run_fetch(['brew', 'fetch', *names], env, deadline)
    if selections is None: return {'files': None}
    files = safety.cached(selections, env)
    lost = [path for path in files if not os.path.exists(path)]
    if lost: raise ValueError(f"Homebrew fetched something else than it would install: no {', '.join(lost)}")
    return {'files': files}


FAILURES = (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile)


def fetch(plan, env, **options):
    """What fetch_all() returns. A fetch that ends any other way keeps no download."""
    fetched = {}
    try: return fetch_all(plan, env, fetched, **options)
    except BaseException:
        discard(fetched)
        raise


def fetch_all(plan, env, fetched, *, toolchains, safety, approved=False, limit=FETCH_LIMIT):
    """Before the Mac is held, fetch what execute() will install, for the steps it will then run by the same rules.
    Returns {'fetched': {LABEL/TOOL: fetch_step()'s record}, 'installs': [LABEL/TOOL, ...]}, the first in fetched. If one cannot be fetched,
    or a fetch command broke a tool, it keeps no download and returns the setup's result, and nothing is installed."""
    deadline, snapshot, before = time.monotonic() + limit, safety.discover(plan, env), None
    result, installs, states = {}, [], {}
    upgrading = any(step.get('upgrade') for step in plan['steps'])
    if upgrading: env = {**env, **safety.FRESH}

    def failed(error, **more):
        discard(fetched)
        return {'passed': False, 'toolchains': result, 'error': f"{error}. Nothing was installed, and the Mac was not held", **more}

    for step in plan['steps']:
        label, name = step['label'], step['tool']
        own = f'{label}/{name}'
        configured = toolchains.environment({label: plan['toolchains'][label]}, env)
        reading, prerequisites = toolchains.check_tool(step['verify'], configured), {
            states[label, dependency] for dependency in step.get('after', [])}
        if reading['verdict'] == 'ok' and not step.get('upgrade'):
            states[label, name] = 'ok'
            continue
        states[label, name] = 'left'  # execute() says why, once it has checked again.
        if upgrading and not step.get('upgrade'): continue
        if 'left' in prerequisites or not step.get('provider') or step.get('needs') or safety.conflicts(snapshot, step): continue
        early = 'to install' in prerequisites
        asked = safety.approval(snapshot, step, env)
        if safety.own_python(plan, asked): continue
        if asked and not approved:
            # Homebrew may not know the package until the tool before it is installed.
            if not (early and step['provider'] in ('brew', 'brew-cask')): continue
            record = {'deferred': 'it needs approval as things are now'}
        elif not fetches(step): record = None
        else:
            print(f'queuekeeper: fetching {own}', file=sys.stderr, flush=True)
            command, failure = step['provider'] == 'command', None
            if command and before is None: before = safety.state(snapshot, env, toolchains.verify_each)
            try: record = fetch_step(step, safety.homebrew(configured), safety, deadline, early)
            except FAILURES as error: failure = error
            if command:
                after = safety.state(snapshot, env, toolchains.verify_each)
                broken, changed = safety.broken(before, after), safety.changed(before, after)
                if broken:
                    return failed(f"Fetching {own} broke {', '.join(each['name'] for each in broken)}. Repair it on that "
                                  "Mac before you repeat setup", broken=broken, upgraded=changed)
                if changed:
                    print(f"queuekeeper: installed packages changed while {own} was fetched, by its fetch command or by "
                          f"other work: {safety.changes(changed)}", file=sys.stderr, flush=True)
                before = after
            if failure is not None:
                result.setdefault(label, {})[name] = {**reading, 'action': 'not fetched', 'detail': str(failure)}
                return failed(f'Could not fetch {own}')
        if record is not None: fetched[own] = record
        if record and 'deferred' in record:
            print(f"queuekeeper: {own} is fetched only once the tools it comes after are installed, while setup holds the "
                  f"Mac: {record['deferred']}", file=sys.stderr, flush=True)
        states[label, name] = 'to install'
        installs.append(own)
    return {'fetched': fetched, 'installs': installs}


def discard(fetched):
    for record in fetched.values():
        if 'staged' in record: shutil.rmtree(record['staged'], ignore_errors=True)


def not_fetched(step, env, safety, fetched):
    """Why this step must not install now, or None: it would download while it holds the Mac, or install something else
    than was fetched, because the Mac changed in between."""
    record = fetched.get(f"{step['label']}/{step['tool']}")
    if record is None: return 'nothing was fetched for it'
    if 'deferred' in record or record.get('files', None) is None: return None
    files = {path for each in fetched.values() for path in each.get('files') or []}
    try: missing = safety.unfetched(step, env, files)
    except ValueError as error: return str(error)
    return f"Homebrew would now install what was not fetched: {', '.join(missing)}" if missing else None


def execute_provider(step, env, scripts):
    """Install step. Its 'fetched' is what fetch_step() did for it beforehand; without it, or if that was deferred, a
    download and a command's `fetch` run here first."""
    record = step.get('fetched')
    ready = record is not None and 'deferred' not in record
    if step['provider'] == 'download':
        if ready: publish(step, Path(record['staged']))
        else: download(step)
        return
    if 'fetch' in step and not ready: run_fetch(step['fetch'], env, time.monotonic() + LIMIT)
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


def execute(plan, scripts, env, *, toolchains, safety, provider=execute_provider, approved=False,
            fetched=None):
    """Run under the receiver's exclusive admission. Fresh verification is the retry record. approved: the operator
    accepts steps that upgrade installed packages or whose effects cannot be known. fetched: what fetch() fetched, so
    that nothing else is installed; without it each step fetches as it installs."""
    result = {}
    snapshot, before = safety.discover(plan, env), None
    upgrading = any(step.get('upgrade') for step in plan['steps'])
    for step in plan['steps']:
        label, name = step['label'], step['tool']
        entry = plan['toolchains'][label]
        configured = toolchains.environment({label: entry}, env)
        tools = result.setdefault(label, {})
        verify = step['verify']
        reading = toolchains.check_tool(verify, configured)
        if reading['verdict'] == 'ok' and not step.get('upgrade'):
            tools[name] = {**reading, 'action': 'already verified'}
            continue
        if upgrading and not step.get('upgrade'):
            tools[name] = {**reading, 'action': 'left', 'detail': 'An upgrade installs no other tool; set the toolchain up'}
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
        if own_change := safety.own_python(plan, asked):
            tools[name] = {**reading, 'action': 'refused', 'detail': own_change}
            continue
        if asked and not approved:
            tools[name] = {**reading, 'action': 'refused',
                           'detail': f"{safety.explain(asked)}. Review it, then repeat with {safety.APPROVE}"}
            continue
        if fetched is not None and fetches(step):
            changed = not_fetched(step, safety.homebrew(configured), safety, fetched)
            if changed:
                tools[name] = {**reading, 'action': 'refused',
                               'detail': f'The Mac changed after setup fetched: {changed}. Repeat setup to fetch again'}
                continue
            step = {**step, 'fetched': fetched[f'{label}/{name}']}
        packages = [*asked['dependents'], *(each['name'] for each in asked['upgrades'])] if asked else []
        if before is None or not set(packages) <= set(before['asked']):
            before = safety.state(snapshot, env, toolchains.verify_each, packages)
        failure = None
        try:
            provider(step, safety.homebrew(configured), scripts)
        except FAILURES as error:
            failure = str(error)
        reading = toolchains.check_tool(verify, configured)
        tools[name] = {**reading, 'action': 'failed' if failure is not None or reading['verdict'] != 'ok' else
                       'upgraded' if step.get('upgrade') else 'installed'}
        if reading['verdict'] == 'wrong version' and step['provider'] in ('brew', 'brew-cask'):
            tools[name]['detail'] = (f"Homebrew's {step['package']} is not the version wanted, or another comes first on "
                                     "the toolchain's paths")
        if failure is None and step['provider'] in ('brew', 'brew-cask') and (step.get('upgrade') or reading['verdict'] != 'ok'):
            try: hidden = safety.hidden(step, reading.get('path'), configured)
            except FAILURES: hidden = None  # The path in the reading still says what runs.
            if hidden:
                tools[name].update(action='failed', detail=safety.hiding(hidden),
                                   verdict='unverified' if reading['verdict'] == 'ok' else reading['verdict'])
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
            if action['action'] in ('installed', 'upgraded', 'already verified'):
                tools[name] = {**final[label][name], 'action': action['action']}
    return {'passed': toolchains.passed(result), 'toolchains': result}


def install(root, there, names, revision, *, json_output=False, approved=False, kept=None, upgrade=(), bootstrap=False):
    """Install the toolchains names as project root has landed them at revision, on the Mac at there or with None on this
    one, and return the exit status. kept, a dict, receives the report. upgrade names each LABEL/TOOL that Homebrew
    brings to its current version although it passes its check, and then nothing else is installed: the caller has shown
    what that changes (toolchain_upgrade).

    This Mac runs the same receiver as another, with the environment of this command in place of a login shell's, as
    the check of this Mac does, and takes admission from the Queuekeeper that runs here."""
    from . import detached, farm, remote, toolchain_plan, toolchain_safety, toolchains
    from .config import TOOLKIT_ROOT

    if not names:
        raise ValueError('Name the toolchain to install with --toolchain LABEL; use --plan to review')
    host = there or farm.THIS_MAC[0]
    plan = toolchain_plan.build(root, host, names, revision)
    destination = sys.stderr if json_output else sys.stdout
    for step in plan['steps']:
        if f"{step['label']}/{step['tool']}" in upgrade: step['upgrade'] = True
    for line in () if upgrade else toolchain_plan.lines(plan):
        print(line, file=destination, flush=True)
    source = Path(__file__).read_text()
    request = {'modules': {'toolchains': Path(toolchains.__file__).read_text(),
                           'toolchain_safety': Path(toolchain_safety.__file__).read_text(),
                           'toolchain_install': source},
               'request': {'plan': toolchain_plan.for_target(plan), 'scripts': script_bytes(root, plan),
                           'approved': approved}, **({} if there else {'toolkit': str(TOOLKIT_ROOT)})}

    def payload(with_admission):
        # A farm Mac can have Homebrew and Python but no checkout to take admission with. Carry just
        # the launcher's own committed core, never a project's plugin, in the bounded setup request.
        if with_admission:
            from . import git_state
            archive = subprocess.run(['git', '-C', str(TOOLKIT_ROOT), 'archive', '--format=tar.gz', 'HEAD',
                                      'bin/qk', 'src/python'], env=git_state.environment(), check=True,
                                     stdout=subprocess.PIPE, timeout=120)
            request['admission'] = base64.b64encode(archive.stdout).decode()
        data = json.dumps(request).encode()
        if len(data) > TRANSFER_LIMIT:
            raise ValueError('Toolchain installation request is too large')
        return data

    data = payload(bootstrap)
    receiver_source = source[:source.rindex("\nif __name__ == '__main__':")] + '\nreceiver()\n'
    retry = shlex.join(['qk', 'remote', 'setup', *[word for name in names for word in ('--toolchain', name)],
                        *(['--upgrade'] if upgrade else ['--host', host]), '--rev', plan['revision'],
                        *([toolchain_safety.APPROVE] if approved else [])])

    def send(data):
        if there:
            # Apart from the connection, so that this Mac's sleep cannot cut an installer off (vocaro/queuekeeper#739).
            status, output = detached.run(there, shlex.split(remote.host_command(receiver_source, '')), data=data,
                                          limit=FETCH_LIMIT + 2 * LIMIT + 120, lock=remote.SETUP_LOCK, separate=True,
                                          show=lambda line: print(line, file=sys.stderr, flush=True))
        else:
            # No limit of its own: each part has one, and giving up on it would leave an install in admission's queue.
            completed = subprocess.run([sys.executable, '-c', receiver_source], input=data, stdout=subprocess.PIPE)
            status, output = completed.returncode, completed.stdout
        if status:
            raise ValueError(f'Receiver exited {status}')
        return json.loads(remote.last_line(output.decode()))

    try:
        result = send(data)
        if there and not bootstrap and result == NEEDS_ADMISSION:
            result = send(payload(True))
        if not isinstance(result, dict) or not isinstance(result.get('passed'), bool):
            raise ValueError('Receiver returned an incomplete installation result')
        if result['passed'] and (not toolchains.complete(plan['toolchains'], result.get('toolchains'))
                                 or not toolchains.passed(result['toolchains'])):
            raise ValueError('Receiver did not verify every tool in the reviewed plan')
    except remote.Unavailable as error:
        result = {'passed': False, 'error': f'Nothing was installed: {error}'}
    except (OSError, ValueError, KeyError, TypeError, remote.Lost, subprocess.SubprocessError) as error:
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
                if upgrade and reading['action'] == 'already verified': continue
                print(f"{label}: {name}: {reading['verdict']} ({reading['action']}) {reading.get('detail', '')}".rstrip())
                if reading.get('upgraded'):
                    print(f"  upgraded: {toolchain_safety.changes(reading['upgraded'])}")
                if 'step' in reading:
                    step = reading['step']
                    if 'fetch' in step:
                        print(f"  Owner, on {host}, first: {shlex.join(step['fetch'])}")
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
    """Receive a bounded private payload, fetch without admission, since a download uses little of a Mac and a slot would
    keep whole-host work off it, then install under the receiving toolkit's normal admission."""
    data = sys.stdin.buffer.read(TRANSFER_LIMIT + 1)
    if len(data) > TRANSFER_LIMIT:
        raise ValueError('Toolchain installation request is too large')
    request = json.loads(data)
    with tempfile.TemporaryDirectory(prefix='qk-toolchain-install-') as temporary:
        stage = Path(temporary)
        for name in ('toolchains', 'toolchain_install', 'toolchain_safety'):
            (stage / f'{name}.py').write_text(request['modules'][name])
        (stage / 'request.json').write_text(json.dumps(request['request']))
        checkout = Path(request.get('toolkit') or
                        Path(os.environ.get('QUEUEKEEPER_CHECKOUTS_DIR', str(Path.home() / 'Development'))) / 'queuekeeper')
        if not checkout.is_absolute():
            raise ValueError('Queuekeeper checkouts directory must be absolute')
        if not (checkout / 'bin/qk').is_file():
            if 'admission' not in request:
                print(json.dumps(NEEDS_ADMISSION))
                return
            import io
            checkout = stage / 'admission'
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(request['admission'])), mode='r:gz') as archive:
                archive.extractall(checkout, filter='data')
        project = checkout
        if not (project / 'queuekeeper.json').is_file():  # As a package manager installs it. Admission needs a project.
            project = stage
            (stage / 'queuekeeper.json').write_text(json.dumps({'schemaVersion': 1, 'name': 'Toolchain setup'}))
        # Admission names its command, which this keeps short enough to say what is installed.
        launcher = stage / 'install-toolchain'
        launcher.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} toolchain_install.py install\n")
        launcher.chmod(0o700)
        output = {'stdin': subprocess.DEVNULL, 'stdout': sys.stderr, 'stderr': sys.stderr}
        fetching = subprocess.run([sys.executable, str(stage / 'toolchain_install.py'), 'fetch'], cwd=checkout, **output)
        if fetching.returncode or not (stage / 'fetched.json').is_file():
            print(json.dumps({'passed': False, 'error': f'Fetching exited {fetching.returncode}. Nothing was installed, and '
                                                        'the Mac was not held'}))
            return
        found = json.loads((stage / 'fetched.json').read_text())
        if 'fetched' not in found:
            print(json.dumps(found))
            return
        try:
            command = [sys.executable, str(checkout / 'bin/qk'), '--project', str(project), 'admit', '--here', '--exclusive',
                       '--time-limit', str(LIMIT), '--', './install-toolchain', described(request['request']['plan'], found['installs'])]
            completed = subprocess.run(command, cwd=stage, **output)
        finally: discard(found['fetched'])
        result = stage / 'result.json'
        if not result.is_file() or completed.returncode:
            print(json.dumps({'passed': False, 'error': f'Receiver installation admission exited {completed.returncode}; recheck before retrying'}))
            return
        print(result.read_text())


def described(plan, installs):
    """What setup is about to install, for `qk admissions`: "PROJECT/LABEL: TOOL, TOOL"."""
    said = []
    for label in plan['toolchains']:
        names = [name for each, _, name in (own.partition('/') for own in installs) if each == label]
        said.append(f"{plan['project']}/{label}: {', '.join(names) or 'checking only'}")
    return '; '.join(said)


if __name__ == '__main__':
    import toolchains
    import toolchain_safety

    stage = Path(__file__).resolve().parent
    request = json.loads((stage / 'request.json').read_text())
    options = {'toolchains': toolchains, 'safety': toolchain_safety, 'approved': request['approved']}
    if sys.argv[1] == 'fetch':
        found = fetch(request['plan'], os.environ, **options)
        (stage / 'fetched.json').write_text(json.dumps(found))
    else:
        fetched = json.loads((stage / 'fetched.json').read_text())['fetched']
        report = execute(request['plan'], request['scripts'], os.environ, fetched=fetched, **options)
        actual = toolchains.verify_each(request['plan']['toolchains'], os.environ)
        toolchains.keep(request['plan']['project'], request['plan']['revision'], actual, declarations=request['plan']['toolchains'])
        (stage / 'result.json').write_text(json.dumps(report))
