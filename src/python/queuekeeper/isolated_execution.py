"""Trusted dispatch and guest bootstrap for isolated command lanes.

Providers are selected by toolkit code on the physical Mac. No project configuration,
plugin, executable or environment variable can install an executor. The remote transport
must deliver to a trusted receiver, independently of the candidate's toolkit.
"""
import contextlib
from dataclasses import dataclass
from types import SimpleNamespace
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import time

from . import config, guest_network, isolation_receipts, isolation, offload_host as host, pins, place_holder, processes, providers, remote, resources
from .waiting import stretched

PREPARE, PREPARE_MOST = 300, 1200  # seconds: a busy Mac boots a VM slowly, but may not hold its slots for ever
MAX_TREE = 256 * 1024 * 1024
MAX_EXPORT = 16 * 1024 * 1024
EXPORTS = isolation_receipts.EXPORTS
GUEST = 'QUEUEKEEPER_ISOLATED_GUEST'
# Set only by the trusted bootstrap in the process running inside the provisioned identity.
_guest_lane = None


class NoVerdict(RuntimeError):
    """The attempt started but cannot establish a lane verdict."""


def no_verdict_reason(error):
    """The kind of failure, and Queuekeeper's own words for it. Other kinds, such as an OSError or one from decoding
    what a guest sent, can hold paths or guest output, so only their names are given."""
    name = type(error).__name__
    if type(error) not in (ValueError, TimeoutError, isolation.Invalid, isolation.Unavailable) or not str(error): return name
    return f"{name}: {' '.join(str(error).split())[:300]}"


def provider_for(provider):
    """Operator-owned adapter lookup, independent of project plugin declarations (providers.adapter)."""
    return providers.adapter(provider)


def transport_for(mac):
    """Operator-owned transport lookup. It must call receive on the original physical parent."""
    if mac.get('ssh'):
        from . import isolated_transport
        return isolated_transport.send
    return None


def git(root, *words, data=None):
    # Git object reads do not run candidate hooks, filters, launchers or plugins. Never
    # forward credential helpers, alternate indexes, object stores or replacement refs.
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/var/empty', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0',
           'GIT_NO_LAZY_FETCH': '1', 'GIT_ALLOW_PROTOCOL': '', 'GIT_TERMINAL_PROMPT': '0'}
    result = subprocess.run(['/usr/bin/git', '-C', str(root), '-c', 'core.hooksPath=/dev/null',
                             '-c', 'core.fsmonitor=false', *words], input=data, capture_output=True,
                            env=env, timeout=120)
    if result.returncode:
        raise isolation.Unavailable(f'cannot package or verify Git tree ({words[0]})')
    if len(result.stdout) > MAX_TREE:
        raise isolation.Unavailable('isolated Git input exceeds its size limit')
    return result.stdout


def revision(root, ref):
    return git(root, 'rev-parse', '--verify', f'{ref}^{{commit}}').decode().strip()


def safe_path(name):
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or path.as_posix() != name or '\\' in name
            or any(part in ('..', '.', '.git') for part in (p.lower() for p in path.parts))):
        raise isolation.Invalid(f'unsafe isolated path {name!r}')
    return path


def entries(root, commit):
    for entry in git(root, 'ls-tree', '-rtz', commit).split(b'\0'):
        if not entry: continue
        header, name = entry.split(b'\t', 1)
        mode, kind, oid = header.decode().split()
        name = os.fsdecode(name)
        safe_path(name)
        if kind not in ('blob', 'tree'):
            raise isolation.Unavailable('isolated input contains a submodule or unsupported Git object')
        if mode == '120000':
            target = os.fsdecode(git(root, 'cat-file', 'blob', oid))
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
            safe_path(resolved)
            if target.startswith('/'):
                raise isolation.Invalid(f'absolute link in isolated input: {name}')
        yield mode, kind, oid, name


def clean_tree(root, commit):
    """Compare raw tracked bytes and mode, without running Git clean filters on the host."""
    if revision(root, 'HEAD') != commit:
        return False
    for mode, kind, oid, name in entries(root, commit):
        path = root / name
        try: info = path.lstat()
        except OSError: return False
        if kind == 'tree':
            if not stat.S_ISDIR(info.st_mode): return False
            continue
        if mode == '120000':
            if not stat.S_ISLNK(info.st_mode): return False
            contents = os.fsencode(os.readlink(path))
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TREE: return False
            if bool(info.st_mode & stat.S_IXUSR) != (mode == '100755'): return False
            contents = path.read_bytes()
        digest = hashlib.sha1(f'blob {len(contents)}\0'.encode() + contents).hexdigest()
        if digest != oid: return False
    return not git(root, 'ls-files', '--others', '--exclude-standard', '-z')


@dataclass(frozen=True)
class Tree:
    commit: str
    pack: bytes

    @classmethod
    def take(cls, root, commit):
        # Only the selected commit and its tree, never history, Git configuration or remotes.
        objects = {commit, git(root, 'rev-parse', f'{commit}^{{tree}}').decode().strip()}
        objects.update(oid for _, _, oid, _ in entries(root, commit))
        names = ('\n'.join(sorted(objects)) + '\n').encode()
        sizes = git(root, 'cat-file', '--batch-check=%(objectsize)', data=names)
        if sum(int(size) for size in sizes.splitlines()) > MAX_TREE:
            raise isolation.Unavailable('isolated Git input exceeds its size limit')
        pack = git(root, 'pack-objects', '--stdout', '--window=0', data=names)
        return cls(commit, pack)

    def install(self, root, *, checkout=False, git_directory=None):
        if not re.fullmatch('[0-9a-f]{40}', self.commit) or len(self.pack) > MAX_TREE:
            raise isolation.Invalid('invalid isolated Git input')
        root.mkdir(mode=0o700)
        git(root, 'init', '--quiet', '--template=',
            *([] if git_directory is None else [f'--separate-git-dir={git_directory}']))
        git(root, 'index-pack', '--stdin', data=self.pack)
        if revision(root, self.commit) != self.commit:
            raise isolation.Invalid('isolated Git commit differs')
        ((git_directory or root / '.git') / 'shallow').write_text(self.commit + '\n')
        list(entries(root, self.commit))
        if checkout:
            git(root, 'checkout', '--quiet', '--detach', self.commit)
            if not clean_tree(root, self.commit):
                raise isolation.Invalid('staged isolated tree differs from the selected commit')

    def project(self, root):
        return json.loads(git(root, 'show', f'{self.commit}:queuekeeper.json'))


@dataclass(frozen=True)
class Sibling:
    name: str
    tree: Tree
    variable: str | None


@dataclass(frozen=True)
class Workload:
    project: Tree
    toolkit: Tree
    siblings: tuple
    lane: str
    requirement: isolation.Requirement
    arguments: tuple
    expect: int | None
    vm_policy: dict | None = None
    origin_parent: str | None = None

    def identity(self):
        return {'project': self.project.commit, 'toolkit': self.toolkit.commit, 'lane': self.lane,
                'siblings': {item.name: item.tree.commit for item in self.siblings},
                'isolation': str(self.requirement), 'arguments': list(self.arguments), 'expect': self.expect,
                **({'vmPolicy': self.vm_policy, 'originParent': self.origin_parent} if self.vm_policy else {})}


def plugin_paths(project):
    """Gather sibling declarations without config.plugins' import lookups on the host."""
    found = dict(config.siblings(project.get('siblings', {})))
    for entry in project.get('plugins', []):
        if not isinstance(entry, dict) or not entry.get('path'): continue
        word = entry['path']
        if not isinstance(word, str): raise isolation.Invalid('isolated plugin path must be a string')
        path = PurePosixPath(word)
        if path.is_absolute() or '..' in path.parts[1:] or '\\' in word:
            raise isolation.Invalid(f'plugin path cannot be staged: {word}')
        if path.parts and path.parts[0] == '..':
            if len(path.parts) < 2: raise isolation.Invalid(f'plugin path cannot be staged: {word}')
            safe_path(path.parts[1])
            found.setdefault(path.parts[1], None)
    return found


def committed(root, toolkit, project):
    """The commits of the project and the toolkit that a guest is given, both with nothing uncommitted."""
    commit = revision(root, 'HEAD')
    if not clean_tree(root, commit) or project != json.loads(git(root, 'show', f'{commit}:queuekeeper.json')):
        raise isolation.Unavailable('isolated runs currently need a clean committed project tree')
    kit = revision(toolkit, 'HEAD')
    if not clean_tree(toolkit, kit):
        raise isolation.Unavailable('isolated runs need a clean trusted Queuekeeper checkout')
    return commit, kit


def package(root, toolkit, project, lane, request, arguments, expect, *, vm_policy=None):
    root, toolkit = Path(root), Path(toolkit)
    if safe_path(lane).name != lane: raise isolation.Invalid("invalid isolated lane name")
    commit, kit = committed(root, toolkit, project)
    pending, selected = plugin_paths(project), {}
    held = pins.held() or {}
    while pending:
        name, declaration = pending.popitem()
        if name in ('project', 'toolkit', 'home', 'state', '.git-data') or safe_path(name).name != name:
            raise isolation.Invalid(f'sibling name cannot be staged: {name}')
        exact = declaration.get('revision') if isinstance(declaration, dict) else None
        variable = config.sibling_variable(declaration)
        if variable and (variable.startswith(('QUEUEKEEPER_', 'HEAVY_', 'GIT_', 'SSH_', 'PYTHON', 'DYLD_'))
                         or variable in ('PATH', 'HOME', 'TMPDIR', 'USER', 'LOGNAME', 'SHELL')):
            raise isolation.Invalid(f'sibling variable cannot be exported in isolation: {variable}')
        if name in selected:
            if (exact and selected[name].tree.commit != exact or
                    variable and selected[name].variable != variable):
                raise isolation.Invalid(f'conflicting pinned sibling {name}')
            continue
        pin = held.get(name)
        source = Path(pin['root']) if pin else pins.clone(root, name)
        if not source.is_dir(): raise isolation.Unavailable(f'cannot stage sibling {name}')
        selected_commit = revision(source, pin['commit'] if pin else exact or pins.MAIN)
        if exact and exact != selected_commit:
            raise isolation.Invalid(f'conflicting pinned sibling {name}')
        selected[name] = Sibling(name, Tree.take(source, selected_commit), variable)
        if 'queuekeeper.json' in {entry[3] for entry in entries(source, selected_commit)}:
            for more, value in plugin_paths(json.loads(git(source, 'show', f'{selected_commit}:queuekeeper.json'))).items():
                if more in pending and pending[more] and value and pending[more] != value:
                    raise isolation.Invalid(f'conflicting sibling declarations for {more}')
                if more not in pending or value: pending[more] = value
    workload = Workload(Tree.take(root, commit), Tree.take(toolkit, kit), tuple(selected.values()), lane,
                        request, tuple(arguments), expect, vm_policy, host.hardware_id() if vm_policy else None)
    if sum(len(tree.pack) for tree in [workload.project, workload.toolkit, *(s.tree for s in workload.siblings)]) > MAX_TREE:
        raise isolation.Unavailable('isolated workload exceeds its input size limit')
    return workload


def guest_environment(directory, workload):
    home, state = directory / 'home', directory / 'state'
    for path in (home, state, home / 'tmp'): path.mkdir(mode=0o700)
    staged = {item.name: {'commit': item.tree.commit, 'root': str(directory / item.name), 'variable': item.variable}
              for item in workload.siblings}
    return {'HOME': str(home), 'TMPDIR': str(home / 'tmp'), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin',
            'QUEUEKEEPER_ROOT': str(directory / 'toolkit'), pins.VARIABLE: pins.encoded(staged),
            'HEAVY_SLOT_DIR': str(state / 'slots'), 'QUEUEKEEPER_GATE_LOCK_FILE': str(state / 'gate'),
            'HEAVY_SLOTS': '1', 'HEAVY_SLOTS_MAX': '1', GUEST: str(directory / 'project'),
            'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}


def stage(directory, workload):
    """Run only inside a fresh provider-owned identity. The provider supplies its private directory."""
    # macOS temporary paths may pass through /tmp or /var symlinks. The
    # guest CLI resolves its project root before checking the selected lane.
    directory = Path(directory).resolve(strict=True)
    metadata = directory / '.git-data'
    metadata.mkdir(mode=0o700)
    for name, tree in [('project', workload.project), ('toolkit', workload.toolkit),
                       *((item.name, item.tree) for item in workload.siblings)]:
        safe_path(name)
        tree.install(directory / name, checkout=True, git_directory=metadata / name)
    return guest_environment(directory, workload)


def guest_main(workload, directory, *, desktop=False):
    """Trusted guest entry after staging, in a fresh process with guest_environment, never on the supervisor."""
    from . import cli
    global _guest_lane
    directory = Path(directory).resolve(strict=True)
    root = directory / 'project'
    if Path(cli.TOOLKIT_ROOT).resolve() != (directory / 'toolkit').resolve():
        raise isolation.Invalid('isolated bootstrap must use the selected guest toolkit')
    if os.environ.get(GUEST) != str(root) or resources.TOKEN in os.environ:
        raise isolation.Invalid('isolated bootstrap needs a fresh local execution context')
    for name, tree in [('project', workload.project), ('toolkit', workload.toolkit),
                       *((item.name, item.tree) for item in workload.siblings)]:
        if not clean_tree(directory / name, tree.commit):
            raise isolation.Invalid(f'wrong staged isolated tree: {name}')
    _guest_lane = (root, workload.lane, workload.requirement, desktop)
    try:
        return cli.main(['--project', str(root), 'run', '--here',
                         *(['--expect', str(workload.expect)] if workload.expect is not None else []),
                         workload.lane, '--', *workload.arguments])
    finally: _guest_lane = None


def guest_selected(root, name, required):
    return (_guest_lane is not None and _guest_lane[:2] == (root, name)
            and (not required or required == {name: _guest_lane[2]}))


def guest_config(root, project):
    if _guest_lane and _guest_lane[0] == root:
        lane = project['lanes'][_guest_lane[1]]
        lane.pop('isolation', None)
        if _guest_lane[3]:
            # The pinned console runner already holds these guards through setup, work and collection.
            # Do not acquire the native SSH/workstation lease or try to wake a sleeping guest.
            for key in ('foreground', 'display', 'unlockedScreen', 'apps', 'holdReason'):
                lane.pop(key, None)
        project.get('queue', {}).get('reuseGate', {}).pop(_guest_lane[1], None)
    return project


def guest_nested(root, command):
    """The marker only restricts child commands. It never authorizes bypassing isolation resolution."""
    if not os.environ.get(GUEST) or _guest_lane is not None: return
    if root != Path(os.environ[GUEST]) or command not in ('run', 'admit', 'unittest', 'python-path'):
        raise isolation.Invalid('unsupported nested isolated Queuekeeper command')
    if command != 'python-path' and not resources.inherited():
        raise isolation.Invalid('nested isolated Queuekeeper work needs its guest admission')


def collect_files(directory, *, root=None):
    # The provider calls after workload quiescence. Check the complete path from its
    # private root, not just the final file. Never follow a link or export a hard link.
    if root is not None:
        relative = directory.relative_to(root)
        for part in relative.parents:
            if (root / part).is_symlink(): raise isolation.Invalid('unsafe isolated export directory')
    if directory.is_symlink(): raise isolation.Invalid('unsafe isolated export directory')
    files = {}
    for name in EXPORTS:
        target = directory / name
        if not target.exists() and not target.is_symlink(): continue
        if target.is_symlink() or not target.is_file() or target.resolve().parent != directory.resolve():
            raise isolation.Invalid(f'unsafe isolated export {name}')
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EXPORT:
                raise isolation.Invalid('unsafe or oversized isolated export')
            files[name] = stream.read(MAX_EXPORT + 1)
    if sum(map(len, files.values())) > MAX_EXPORT: raise isolation.Invalid('isolated exports are too large')
    return files


def retain(attempt, expected, result):
    """Validate the provider's bounded, regular-file transfer before publishing any verdict."""
    if not isinstance(result, dict) or result.get('attempt') != attempt['id'] or result.get('workload') != expected:
        raise isolation.Invalid('isolated evidence belongs to a different attempt or workload')
    files = result.get('files')
    if (not isinstance(files, dict) or files.keys() - set(EXPORTS)
            or any(not isinstance(value, bytes) for value in files.values())
            or sum(map(len, files.values())) > MAX_EXPORT):
        raise isolation.Invalid('unapproved or oversized isolated exports')
    parent = host.admission_directory() / 'environment-evidence'
    parent.mkdir(mode=0o700, exist_ok=True)
    directory = parent / attempt['id']
    if not directory.exists():
        # A dead collector leaves either a complete durable directory or a temporary
        # directory that recovery can ignore. It can never leave a partial final export.
        with tempfile.TemporaryDirectory(prefix='.collect-', dir=parent) as temporary:
            staged = Path(temporary) / 'evidence'
            staged.mkdir(mode=0o700)
            for name, data in files.items():
                with (staged / name).open('xb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            sync_directory(staged)
            staged.rename(directory)
            sync_directory(parent)
    elif collect_files(directory, root=parent) != files:
        raise isolation.Invalid('isolated evidence changed on recovery')
    return {'complete': True, 'directory': str(directory), 'files': sorted(files)}


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


class ExecutionAdapter:
    """Connect the journal's lifecycle to an explicitly trusted workload provider."""
    def __init__(self, backend, workload=None):
        self.backend, self.workload = backend, workload

    def performance(self, attempt):
        measure = getattr(self.backend, 'performance', None)
        return measure(attempt) if callable(measure) else {}

    def inspect(self, provider, source):
        return self.backend.inspect(provider, source)

    def create(self, attempt, *, timeout):
        return self.backend.create(attempt, timeout=timeout)

    def observe(self, attempt, *, timeout):
        return self.backend.observe(attempt, timeout=timeout)

    def run(self, attempt, *, timeout):
        if self.workload is None or attempt.get('workload') != self.workload.identity():
            raise isolation.Invalid('isolated workload is missing or differs from its journal')
        remaining = MAX_EXPORT

        def emit(event):
            nonlocal remaining
            if (not isinstance(event, dict) or event.get('stream') not in ('stdout', 'stderr')
                    or not isinstance(event.get('text'), str)):
                raise isolation.Invalid('invalid isolated output frame')
            data = event['text'].encode()
            if len(data) > remaining: raise isolation.Invalid('isolated output exceeded its limit')
            remaining -= len(data)
            print(event['text'], end='', file=sys.stderr if event['stream'] == 'stderr' else sys.stdout, flush=True)

        result = self.backend.run_workload(attempt, self.workload, timeout=timeout, canceled=processes.requested, emit=emit)
        if not isinstance(result, dict) or type(result.get('exitCode')) is not int or not 0 <= result['exitCode'] < 256:
            raise isolation.Invalid('isolated executor returned no valid exit status')
        return result

    def collect(self, attempt, *, timeout):
        result = self.backend.collect_workload(attempt, timeout=timeout)
        evidence = {"complete": True}
        expected = attempt.get('workload')
        try:
            if not expected: raise isolation.Invalid('isolated workload identity is missing from its journal')
            evidence = retain(attempt, expected, result)
            status = (attempt['commandResult'] or {}).get('exitCode')
            if status in (0, 1, 2):
                receipt = json.loads(result['files']['source.json'])
                if (status == 0 and expected['expect'] is not None and
                        (receipt.get('tests') or {}).get('executed') != expected['expect']):
                    raise isolation.Invalid('isolated result lacks the expected test count')
                if ((status == 0 and receipt.get('outcome') != 'passed') or receipt.get('checkoutMoved') or receipt.get('checkoutChanged')
                        or any(receipt.get(key, {}).get('revision') != value for key, value in
                               [('project', expected['project']), ('toolkit', expected['toolkit'])])
                        or {name: pin['commit'] for name, pin in receipt.get('siblings', {}).items()} !=
                           expected['siblings']):
                    raise isolation.Invalid('isolated passing receipt does not establish the selected trees')
                if not any(name in result['files'] for name in ('run.log', 'compile.log')):
                    raise isolation.Invalid('isolated result lacks its workload log')
                evidence.update(valid=True, source={key: receipt[key] for key in ('outcome', 'tests') if key in receipt})
            return evidence
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            # The provider completed collection, but its evidence cannot establish a verdict.
            # Still remove the environment and release only after verifying absence.
            return {**evidence, 'valid': False, 'reason': str(error)[:200]}

    def dispose(self, attempt, *, timeout):
        return self.backend.dispose(attempt, timeout=timeout)


def receive(root, mac, registration, workload, dispatch, *, if_free=False):
    """Receiver's trusted bootstrap. root is the operator's local mapping for this project.

    Only the data-only verifier sees the candidate on the host. The provider runs the guest
    bootstrap and collects its evidence; no normal remote checkout or host launcher is used.
    """
    if len(json.dumps(workload.identity()).encode()) > 65536:
        raise isolation.Invalid('isolated workload identity exceeds its size limit')
    backend = provider_for(registration['provider'])
    if backend is None: raise isolation.Unavailable('no compatible isolated executor on the receiving Mac')
    with tempfile.TemporaryDirectory(prefix='qk-isolated-input-') as temporary:
        verify = Path(temporary) / 'project'
        workload.project.install(verify)
        project = workload.project.project(verify)
        if workload.toolkit.commit != revision(config.TOOLKIT_ROOT, 'HEAD'):
            raise isolation.Unavailable('receiving toolkit revision differs from the dispatched trusted toolkit')
        toolkit = Path(temporary) / 'toolkit'
        workload.toolkit.install(toolkit)
        pending, supplied, visited = plugin_paths(project), {item.name: item for item in workload.siblings}, set()
        if len(supplied) != len(workload.siblings): raise isolation.Invalid('duplicate isolated sibling')
        while pending:
            name, declaration = pending.popitem()
            if name not in supplied: raise isolation.Invalid(f'missing isolated sibling {name}')
            item = supplied[name]
            exact = declaration.get('revision') if isinstance(declaration, dict) else None
            if exact and exact != item.tree.commit or config.sibling_variable(declaration) not in (None, item.variable):
                raise isolation.Invalid(f'wrong isolated sibling {name}')
            if name in visited: continue
            visited.add(name)
            if safe_path(name).name != name or name in ('project', 'toolkit', 'home', 'state', '.git-data'):
                raise isolation.Invalid(f'unsafe isolated sibling {name}')
            location = Path(temporary) / name
            item.tree.install(location)
            if any(entry[3] == 'queuekeeper.json' for entry in entries(location, item.tree.commit)):
                pending.update(plugin_paths(item.tree.project(location)))
        if visited != supplied.keys(): raise isolation.Invalid('unrequested isolated siblings')
    required = isolation.requirements(project, [workload.lane], isolation.operator(root),
                                      additions=[workload.requirement])
    request = required[workload.lane]
    provider = providers.BY_KIND[request.kind]
    if ((registration['provider'], registration['profile']) != (provider, request.profile)
            or not request.matches(registration.get('contract'))):
        raise isolation.Invalid('receiving registration does not meet the workload requirement')
    if request.kind == 'clean-vm':
        policy = isolation.vm_policy(project)
        effective = workload.vm_policy
        if effective is not None:
            expected = isolation.effective_vm_policy(project, {"vmPolicy": {
                key: value for key, value in effective.items() if value is not None}})
            if effective != expected or not host.environment_label(workload.origin_parent):
                raise isolation.Invalid('dispatched VM policy differs from the project rule')
            same_parent = workload.origin_parent == mac['id']
            if effective['placement'] == 'local' and not same_parent or effective['placement'] == 'remote' and same_parent:
                raise isolation.Invalid('receiving Mac conflicts with project VM placement')
        elif policy != isolation.vm_policy({}):
            raise isolation.Invalid('project VM policy is absent from the dispatch')
    lane = project['lanes'][workload.lane]
    needs = remote.lane_needs({workload.lane: {**lane, 'isolation': request._asdict()}}, workload.lane)
    if not compatible(backend, registration, lane, needs['guest_gui']):
        raise isolation.Unavailable('guest desktop execution requires a compatible GUI executor')
    if needs['guest_gui']: backend.select_desktop(registration)
    if request.network:
        # Before the wait, so that a run nobody approved takes no place. The approval is used up only once admitted.
        if not callable(getattr(backend, 'allow_network', None)):
            raise isolation.Unavailable('this provider cannot limit a VM to the hosts the lane names')
        guest_network.covering(workload)
    registry = host.EnvironmentRegistry(parent=mac['id'], adapter=ExecutionAdapter(backend, workload))
    claim = resources.EnvironmentClaim(registry, registration, parent_id=mac['id'], labels=needs['labels'],
                                       guest_gui=needs['guest_gui'], dispatch=dispatch)
    limit = lane.get('timeout', processes.DEFAULT_LIMIT)
    if type(limit) not in (int, float) or not 0 < limit <= 86400:
        raise isolation.Invalid('isolated workload needs a finite timeout of at most one day')
    admission_started = time.monotonic()
    with processes.forwarding_signals():
        try:
            with resources.Admission(workload.lane, environment=claim, timeout=0 if if_free else 5400,
                                     exclusive=config.resource_of(workload.lane, lane) == 'exclusive',
                                     model=bool(lane.get('model')), whole_host=bool(lane.get('wholeHost')),
                                     width=config.lane_width(lane) or 1, slot_source=config.slot_source(lane)):
                admission_seconds = time.monotonic() - admission_started
                # Admitted, the lane needs the place its sender held here no more, and the sender renews it no longer.
                if place := resources.request_place():
                    with contextlib.suppress(OSError, RuntimeError): place_holder.place_held(place)
                attempt = claim.attempt
                if request.network: backend.allow_network(guest_network.take(workload))
                try:
                    attempt.prepare(min(stretched(PREPARE), PREPARE_MOST), workload=workload.identity())
                    attempt.run(limit)
                    ended = attempt.dispose(300, abandoned=processes.requested() is not None)
                except Exception as error:
                    # Before the recovery, which can fail too and would leave this reason unsaid.
                    print(f"queuekeeper: isolated execution ended without a verdict: {no_verdict_reason(error)}", file=sys.stderr)
                    if attempt.record['owner'] is None:
                        from . import environment_attempts
                        ended = environment_attempts.recover(registry, attempt.record['id'], timeout=300)
                        attempt.record = ended
                    else:
                        attempt.dispose(300, abandoned=True)
                    ended = attempt.record
                    if ended['state'] != 'released':
                        raise NoVerdict('isolated environment needs verified recovery') from error
                claim.confirm_end()
        except TimeoutError as error:
            if claim.attempt is None: raise remote.Busy(str(error)) from error
            raise
    version = getattr(backend, 'provider_version', None)
    return {**host.attempt_public(ended), 'absenceConfirmed': ended['absenceConfirmed'],
            'providerVersion': version if host.environment_label(version) else None,
            **({'desktopProtocol': backend.desktop_protocol} if needs['guest_gui'] and ended.get('result') else {}),
            'physicalHost': host.mac_name(),
            **({'receiverAdmissionSeconds': round(admission_seconds, 6)} if registration['provider'] == 'tart' else {})}, ended.get('evidence')


def execute(root, project, args, required, placement, toolkit, *, queue_dispatch=None, queue_entries=(), vm_policy=None):
    """Run the lane on a Mac that can start its environment, waiting for one unless the caller asks once. While it waits
    it holds a place in the queue of each such Mac (remote.EnvironmentPlaces), and whichever way it ends gives them up.
    Its arrival and its place go with every reading and with the run (resources.request_order)."""
    places = remote.EnvironmentPlaces(next(iter(required)), os.urandom(16).hex(), resources.request_started())
    try:
        with resources.request_order(places.started, places.identity):
            return execute_placed(root, project, args, required, placement, toolkit, places, queue_dispatch=queue_dispatch,
                                  queue_entries=queue_entries, vm_policy=vm_policy)
    finally:
        places.leave()


def execute_placed(root, project, args, required, placement, toolkit, places, *, queue_dispatch, queue_entries, vm_policy):
    name, request = next(iter(required.items()))
    vm = vm_policy or isolation.vm_policy(project)
    placement = dict(placement, vm_placement=vm["placement"])
    lanes = {**project['lanes'], name: {**project['lanes'][name], 'isolation': request._asdict()}}
    provider = providers.BY_KIND[request.kind]
    guest_gui = remote.lane_needs(lanes, name)['guest_gui'] or getattr(args, 'unlocked_screen', False)

    def survey():
        return placements(lanes, name, provider, placement, screen=getattr(args, 'unlocked_screen', False))

    immediate = getattr(args, 'if_free', False) or getattr(args, 'offload_only', False)
    from . import environment_doctor
    tried = set()

    def free():
        """The survey, made again once a killed run's VM that kept a Mac busy is gone."""
        observed, found = survey()
        if found.status == resources.BUSY and environment_doctor.recover_waiting(
                found.waiting, tried, tell=lambda words: print(f'queuekeeper: {words}', file=sys.stderr, flush=True)):
            observed, found = survey()
        return observed, found

    # A run with an option of a plugin's was refused before the plugin loaded (parameters.refuse_unread).
    uncovered = (getattr(args, 'serial', False) or getattr(args, 'sibling', None)
                 or getattr(args, 'checkout_slot', None) is not None or getattr(args, 'checkout_wait', None) is not None
                 or getattr(args, 'unlocked_screen', False) or os.environ.get(resources.TOKEN)
                 or (os.environ.get(remote.QUEUE_GATE) and queue_dispatch is None) or os.environ.get(remote.DISPATCHER))

    def refuse_uncovered():
        if uncovered:
            raise isolation.Unavailable('this isolated executor cannot cover the requested run options or nesting. Nothing ran')

    try:
        observed, found = free()
        if found.status == resources.BUSY and not immediate:
            # Before the wait: inside another admission here, a place could wait for the slots its own caller holds.
            refuse_uncovered()
            committed(Path(root), Path(toolkit), project)  # Said now, not after the wait.
            with processes.forwarding_signals():
                found = remote.wait_isolated(lambda: free()[1], 5400, tell=lambda words: print(
                    f'queuekeeper: {name} waits up to 90 minutes for a Mac that can start its VM. {words}', file=sys.stderr),
                    places=places)
    except (OSError, ValueError, remote.Unavailable) as error:
        raise isolation.Unavailable(f'{name} requires isolation {request}. {error}. Nothing ran') from error
    if found.status == resources.BUSY:
        print(f'queuekeeper: {name} is waiting for a compatible isolated executor. {found.words()}', file=sys.stderr)
        return resources.BUSY
    if not found.ready:
        reason = ('Guest desktop execution needs a qualified desktop profile and foreground, display and '
                  'unlockedScreen set to true, with the target in the profile instead of apps' if guest_gui else
                  'No isolation executor is available')
        raise isolation.Unavailable(f'{name} requires isolation {request}. {observed.words()}. {reason}. Nothing ran')
    refuse_uncovered()
    if args.expect is not None and args.expect < 1: raise isolation.Invalid('--expect needs at least 1 test')
    workload = package(root, toolkit, project, name, request, args.passed or [], args.expect,
                       vm_policy=vm if provider == 'tart' and vm != isolation.vm_policy({}) else None)
    _, _, mac, registration = found.ready[0]
    places.hand_over(mac['ssh'])
    deliver = delivery(mac, provider)
    if deliver is None: raise isolation.Unavailable("selected isolated executor became unavailable")
    dispatch = queue_dispatch or os.urandom(16).hex()
    try:
        deadline = time.monotonic() + 5400
        with processes.forwarding_signals():
            while True:
                try:
                    path, record = isolation_receipts.begin(root, mac, registration, workload, dispatch, queue_entries,
                                                            vm_policy=vm if provider == "tart" else None)
                    break
                except isolation_receipts.ProjectBusy as error:
                    if immediate or time.monotonic() >= deadline or processes.requested() is not None:
                        print(f'queuekeeper: {error}', file=sys.stderr)
                        return resources.BUSY
                    # The project's own limit keeps the lane from starting, so it keeps no slot from other work.
                    places.leave()
                    time.sleep(2)
    except isolation_receipts.Pending as error:
        print(f'queuekeeper: {error}', file=sys.stderr)
        return 3
    delivery_started = time.monotonic()
    try:
        public, evidence = deliver(root, mac, registration, workload, dispatch,
                                   if_free=immediate)
    except isolation.Unavailable as error:
        isolation_receipts.write(path, {**record, 'state': 'not-started', 'stage': 'receiver', 'exitStatus': 78})
        raise
    except remote.Busy as error:
        isolation_receipts.write(path, {**record, 'state': 'not-started', 'stage': 'admission', 'exitStatus': 75})
        print(f'queuekeeper: isolated admission busy: {error}', file=sys.stderr)
        return resources.BUSY
    except (NoVerdict, remote.Unavailable, processes.Unconfirmed, processes.TimedOut, processes.Interrupted, TimeoutError, OSError) as error:
        isolation_receipts.write(path, {**record, 'stage': 'cleanup' if isinstance(error, processes.Unconfirmed) else 'delivery'})
        print(f'queuekeeper: isolated attempt {dispatch}: {error}', file=sys.stderr)
        return 3
    if registration['provider'] == 'tart':
        record['deliverySeconds'] = round(time.monotonic() - delivery_started, 6)
    try:
        status = isolation_receipts.finish(root, path, record, public, evidence, project['lanes'][name],
                                           whole=not workload.arguments and workload.expect is None)
    except isolation_receipts.Pending as error:
        print(f'queuekeeper: {error}', file=sys.stderr)
        return 3
    print(f'queuekeeper: isolated dispatch {dispatch} on {mac["name"]}: exit {status}', flush=True)
    if public.get('id') and isinstance(evidence, dict):
        print(f'queuekeeper: isolated evidence on {mac["name"]}: attempt {public["id"]}', flush=True)
    return status


def delivery(mac, provider):
    return transport_for(mac) if mac['ssh'] else receive if provider_for(provider) is not None else None


def compatible(backend, registration, lane, desktop):
    if not desktop: return not registration.get('desktopProtocol')
    supports = getattr(backend, 'supports_desktop', None)
    return (not lane.get('apps') and all(lane.get(key) is True for key in ('foreground', 'display', 'unlockedScreen'))
            and registration.get('contract', {}).get('gui') is True and bool(registration.get('desktopProtocol'))
            and callable(supports) and supports(registration) is True)


def placements(lanes, name, provider, placement, *, screen=False):
    desktop = remote.lane_needs(lanes, name)['guest_gui']
    observed = remote.isolated_placement(lanes, name, screen=screen, diagnostic=desktop, **placement)
    if screen:
        return observed, remote.EnvironmentPlacement([], [], observed.refusals)
    backend = provider_for(provider) if desktop else None
    def accepts(item):
        return compatible(backend, item, lanes[name], desktop)
    capable = [item for item in observed.ready if accepts(item[3]) and delivery(item[2], provider) is not None]
    waiting = []
    if observed.waiting:
        parents = [*remote.farm.read(), remote.farm.environment_parent('here')]
        eligible = {row['host'] for row in observed.observations if row.get('registration') and accepts(row['registration'])}
        waiting = [mac['ssh'] for mac in parents if mac['ssh'] in observed.waiting and
                   (not desktop or mac['name'] in eligible) and delivery(mac, provider) is not None]
    return observed, remote.EnvironmentPlacement(capable, waiting, observed.refusals, places={
        host: place for host, place in observed.places.items() if host in waiting},
        unread=[host for host in observed.unread if host in waiting])


def check_queue(project, required, *, protected=None):
    """Check availability before entering project startup, even for a mixed queue."""
    for name, request in required.items():
        if request.network:
            raise isolation.Unavailable(f'{name} asks for the network, which the VM\'s operator approves for one run by hand, '
                                        'so it cannot run in the merge queue. Nothing ran')
        provider = providers.BY_KIND[request.kind]
        lanes = {**project['lanes'], name: {**project['lanes'][name], 'isolation': request._asdict()}}
        try: observed, found = placements(lanes, name, provider, {"vm_placement": isolation.effective_vm_policy(project, protected)["placement"]})
        except (OSError, ValueError, remote.Unavailable) as error:
            raise isolation.Unavailable(f'{name} requires isolation {request}: {error}. Nothing ran') from error
        if not (found.ready or found.waiting):
            raise isolation.Unavailable(f'{name} requires isolation {request}. {observed.words()}. '
                                        'No isolation executor is available. Nothing ran')


def queue_main(root, toolkit, name, requested, dispatch, scope):
    """Entry point started only using the worker's trusted toolkit, bypassing project startup."""
    root, toolkit = Path(root), Path(toolkit)
    try:
        project = isolation.working_tree(root)
        required = isolation.requirements(project, [name], isolation.operator(root),
                                          additions=[isolation.addition(requested)])
        placement = json.loads(scope)
        args = SimpleNamespace(expect=None, passed=[], if_free=placement.pop('if_free', False))
        entries = placement.pop('entries', [])
        vm = placement.pop('vmPolicy', isolation.vm_policy(project))
        return execute(root, project, args, required, placement, toolkit, queue_dispatch=dispatch, queue_entries=entries, vm_policy=vm)
    except (OSError, ValueError, remote.Unavailable, subprocess.SubprocessError) as error:
        print(f'queuekeeper: isolated lane could not establish a verdict: {error}', file=sys.stderr)
        return 3
