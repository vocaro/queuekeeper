"""Host-side disposable Tart provider. Only the parent can certify removal."""
import codecs
import contextlib
import json
import os
from pathlib import Path
import pwd
import socket
import stat
import subprocess
import sys
import tempfile
import time

from queuekeeper import guest_network, isolated_execution as execution, isolated_wire as wire, isolation, offload_host as host, processes, waiting
from . import guest_desktop, tart_baseline as baseline, tart_host as tart, tart_runner, tart_picker, tart_desktop_service, tart_probe, tart_relay

# Tart 2.43.0 drops an exec connection that sends more than about 32 MB (openai/tart#1492), so send less on each.
INPUT_PART = 16 * 1024 * 1024
FLAGS = ('--no-graphics', '--no-audio', '--no-usb-accessories', '--no-clipboard')
BOOT_LIMIT = 180
# A VM that has just started answers slowly, above all when Xcode's tools start for the first time.
ANSWER_LIMIT = 60
OWNER_FILE = 'qk-owner.json'


def available():
    return TartAttempts(host.EnvironmentRegistry(), Path(pwd.getpwuid(os.getuid()).pw_dir))


def incarnation(path):
    """Bind the directory and three independent VM files, including their current device IDs."""
    result = []
    for entry in (path, *(path / name for name in baseline.FILES)):
        info = entry.lstat()
        if (info.st_uid != os.getuid() or (not stat.S_ISDIR(info.st_mode) if entry == path else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
            raise ValueError('Tart resource has an unsafe incarnation')
        result.append([info.st_dev, info.st_ino])
    return result


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0: raise TimeoutError('Tart attempt phase timed out')
    return seconds


def patience(seconds, deadline):
    """How long to wait for one guest answer: longer on a busy Mac, which slows its VMs, but never past the deadline."""
    return min(waiting.stretched(seconds), remaining(deadline))


class TartAttempts:
    def __init__(self, registry, home):
        self.registry = registry
        self.base = baseline.Baselines(registry, home)
        self.records = registry.path.parent / 'tart-attempts'
        self.children = {}
        self.links = {}
        self.no_create = set()
        self.provider_version = None
        self.desktop_protocol = None
        self.measurements = {}
        self.grant = None

    def allow_network(self, grant):
        """Give the next workload what its operator approved (guest_network.take). It is kept in memory alone."""
        self.grant = grant

    def performance(self, attempt):
        return self.measurements.get(attempt['id'], attempt.get('vmPerformance', {}))

    @contextlib.contextmanager
    def measure(self, attempt, phase, *, sample=False):
        """Measure host elapsed time and cheap boundary disk observations."""
        data = self.measurements.setdefault(attempt['id'], {
            'phases': dict(attempt.get('vmPerformance', {}).get('phases', {})),
            'disk': dict(attempt.get('vmPerformance', {}).get('disk', {})),
            'diskExtrema': dict(attempt.get('vmPerformance', {}).get('diskExtrema', {})),
            **({'guestSeconds': attempt['vmPerformance']['guestSeconds']}
               if attempt.get('vmPerformance', {}).get('guestSeconds') else {}),
        })
        if sample and phase == 'prepare':
            self.sample_disk(attempt, 'beforePrepare')
        started = time.monotonic()
        completed = False
        try:
            yield
            completed = True
        finally:
            previous = data['phases'].get(phase, {})
            data['phases'][phase] = {
                'seconds': round(previous.get('seconds', 0) + time.monotonic() - started, 6),
                'calls': previous.get('calls', 0) + 1, 'completed': completed,
            }
            if sample:
                self.sample_disk(attempt, phase)

    def sample_disk(self, attempt, phase):
        observation = {}
        try:
            volume = os.statvfs(self.base.storage)
            observation['availableBytes'] = volume.f_bavail * volume.f_frsize
        except OSError:
            pass
        for key, name in (('baseline', attempt['source']), ('clone', attempt['name'])):
            try:
                path = self.base.vm(name)
                self.private_directory(path)
                files = [(path / name).lstat() for name in baseline.FILES]
                if all(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 for info in files):
                    observation[key] = {'logicalBytes': sum(info.st_size for info in files),
                                        'allocatedBytes': sum(info.st_blocks * 512 for info in files)}
            except (OSError, ValueError):
                pass
        if observation:
            data = self.measurements[attempt['id']]
            data['disk'][phase] = observation
            extrema = data['diskExtrema']
            if 'availableBytes' in observation:
                value = observation['availableBytes']
                extrema['minAvailableBytes'] = min(value, extrema.get('minAvailableBytes', value))
            if 'clone' in observation:
                value = observation['clone']['allocatedBytes']
                extrema['maxCloneAllocatedBytes'] = max(value, extrema.get('maxCloneAllocatedBytes', value))

    def supports_desktop(self, registration):
        return (registration['contract']['network'] == 'none' and
                registration.get('desktopProtocol') in {'desktop-v1-' + mode for mode in guest_desktop.MODES})

    def select_desktop(self, registration):
        item, recipe = self.registration(registration['profile'])
        if ('desktop' not in recipe or item['revision'] != registration['revision']
                or item['baseline'].get('desktopProtocol') != registration['desktopProtocol']
                or guest_desktop.protocol(recipe) != registration['desktopProtocol']):
            raise isolation.Unavailable('guest desktop needs a matching qualified generation')
        self.desktop_protocol = registration['desktopProtocol']

    def installation(self, profile, network):
        if network != 'none': raise isolation.Unavailable('a VM has no network, and this profile asks for one')
        found = self.base.tool.plan({'parentId': self.registry.parent, 'profile': profile,
                                    'network': network, 'install': False})
        if found['action'] != 'use-existing': raise isolation.Unavailable('compatible operator-approved Tart unavailable')
        if int(found['platform']['macOS'].split('.')[0]) < 14:
            raise isolation.Unavailable('Tart guest-agent execution needs macOS 14 or newer on the parent')
        install = found['installation']
        if ('--net-fd' not in install['runOptions'] or 'exec' not in install['baselineCommands'] or
                not set(FLAGS) <= set(install['baselineRunOptions'])):
            raise isolation.Unavailable('Tart lacks required isolated execution options')
        return install

    def registration(self, profile):
        item = self.registry.find(self.registry.read(), ('tart', profile))
        if not item or not item.get('verifiedAt') or not item.get('baseline'):
            raise isolation.Unavailable('Tart profile needs stopped-baseline qualification')
        recipe = baseline.recipe_at(self.registry.path.parent, profile)
        if recipe["runnerVersion"] in tart_runner.RETIRED_RUNNER_VERSIONS:
            raise isolation.Unavailable("the earlier shipped CLI observer is retired; rebuild and requalify")
        if (item['contract'] != recipe['contract'] or item['source'] != recipe['template'] or
                item['baseline'].get('recipeId') != tart.plan_id(recipe)):
            raise isolation.Unavailable('Tart profile recipe or generation changed; qualify again')
        return item, recipe

    def inspect(self, provider, source):
        # Admission passes the private source, not the profile. All bindings for that
        # source must describe the same baseline and ownership.
        items = [item for item in self.registry.read()['registrations'] if item['provider'] == provider and
                 item['source'] == source and item.get('verifiedAt') and item.get('baseline')]
        if not items: raise isolation.Unavailable('Tart source has no qualified baseline')
        item = items[0]
        if any(other['baseline'].get('runnerVersion') in tart_runner.RETIRED_RUNNER_VERSIONS for other in items):
            raise isolation.Unavailable('the earlier shipped CLI observer is retired; rebuild and requalify')
        if any((other['baselineId'], other['ownership']) != (item['baselineId'], item['ownership']) for other in items):
            raise isolation.Unavailable('Tart source has ambiguous baseline ownership')
        install = self.installation(item['profile'], item['contract']['network'])
        identity = self.base.inspect(install, source, timeout=300)
        for candidate in items:
            if host.environment_mode(candidate['contract']) == host.FRESH_MODE:
                _, recipe = self.registration(candidate['profile'])
                proof, _ = self.base.fresh_evidence(source, candidate['profile'], recipe, install, identity)
                if candidate['baseline'].get('provisioningId') != proof:
                    raise ValueError('fresh-provisioning evidence changed; qualify again')
        ownership = 'managed' if self.base.managed_origin(source, item['profile']) else 'imported'
        return {'id': identity, 'stopped': True, 'ownership': ownership}

    def private_directory(self, directory):
        info = directory.lstat()
        if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode) or
                info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise ValueError('Tart inventory must be owned and protected from other users')

    def record_path(self, attempt):
        if not host.attempt_id(attempt['id']) or attempt['name'] != 'qk-' + attempt['id']:
            raise ValueError('invalid Tart attempt identity')
        return self.records / (attempt['id'] + '.json')

    def save(self, attempt, record):
        self.records.mkdir(mode=0o700, exist_ok=True)
        self.private_directory(self.records)
        with tempfile.NamedTemporaryFile(mode='w', dir=self.records, delete=False) as stream:
            try:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, self.record_path(attempt))
                execution.sync_directory(self.records)
            finally:
                with contextlib.suppress(FileNotFoundError): os.unlink(stream.name)

    def record(self, attempt):
        path = self.record_path(attempt)
        if not path.exists() and not path.is_symlink(): return None
        self.private_directory(self.records)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Tart ownership record is unsafe')
        value = json.loads(path.read_text())
        if (value['marker'] != attempt['marker'] or value['storage'] != str(self.base.storage) or
                value['source'] != attempt['source'] or value['baseline'] != attempt['baselineId']):
            raise ValueError('Tart ownership record differs from the attempt')
        return value

    def cli(self, install, *words, timeout):
        return self.base.cli(install, *words, timeout=timeout)

    def current_tool(self, record):
        install = record['installation']
        if tart.digest(Path(install['executable'])) != install['sha256']:
            raise ValueError('Tart executable changed during the attempt')
        return install

    def inventory(self, install, *, timeout):
        found = json.loads(self.cli(install, 'list', '--source', 'local', '--format', 'json', timeout=timeout))
        if (not isinstance(found, list) or any(not isinstance(item, dict) or item.get('Source') != 'local' or
                not isinstance(item.get('Name'), str) for item in found)):
            raise ValueError('Tart did not return its local VM inventory')
        names = {item['Name'] for item in found}
        if len(names) != len(found): raise ValueError('Tart inventory contains ambiguous names')
        return names

    def create(self, attempt, *, timeout):
        with self.measure(attempt, 'prepare', sample=True):
            self.no_create.add(attempt['id'])
            deadline = time.monotonic() + timeout
            self.private_directory(self.base.storage)
            self.private_directory(self.base.vms)
            item, recipe = self.registration(attempt['profile'])
            if (item['revision'], item['baselineId'], item['source'], item['contract']) != (
                    attempt['profileRevision'], attempt['baselineId'], attempt['source'], attempt['contract']):
                raise ValueError('stale Tart baseline generation')
            if attempt.get('workload'):
                required = guest_desktop.protocol(recipe) if 'desktop' in recipe else None
                if required != self.desktop_protocol or required != item['baseline'].get('desktopProtocol'):
                    raise isolation.Unavailable('Tart command and desktop profiles cannot be substituted')
            install = self.installation(attempt['profile'], attempt['contract']['network'])
            self.provider_version = install['version']
            source, name = attempt['source'], attempt['name']
            path = self.base.vm(name)
            if self.record(attempt) or path.exists() or path.is_symlink(): raise ValueError('Tart clone name already exists')
            # Serialize allocation against operator-managed baseline setup. The durable intent
            # precedes the CLI mutation, so a killed creator never grants ownership by name.
            with self.base.tool.locked(timeout=remaining(deadline)):
                # The reservation has just read the original in full (inspect). Before and after the clone its files need only
                # be the ones read then: by their stamps, or read again if those differ (vocaro/queuekeeper#736).
                with self.measure(attempt, 'baselineBeforeClone', sample=True):
                    source_facts = incarnation(self.base.vm(source))
                    if self.base.inspect(install, source, timeout=remaining(deadline), reuse=True) != attempt['baselineId']:
                        raise ValueError('Tart baseline changed before cloning')
                    materials = None
                    if host.environment_mode(item['contract']) == host.FRESH_MODE:
                        proof, materials = self.base.fresh_evidence(source, attempt['profile'], recipe, install, attempt['baselineId'])
                        if proof != item['baseline'].get('provisioningId') or proof != attempt.get('provisioningId'):
                            raise ValueError('fresh-provisioning evidence changed; qualify again')
                if path.exists() or path.is_symlink() or name in self.inventory(install, timeout=remaining(deadline)):
                    raise ValueError('Tart clone destination changed before allocation')
                record = {'marker': attempt['marker'], 'storage': str(self.base.storage), 'source': source,
                          'baseline': attempt['baselineId'], 'installation': install, 'recipe': recipe,
                          'state': 'creating', 'incarnation': None, 'volume': self.base.volume(self.base.vms)}
                if materials:
                    record['bootstrapArtifacts'] = materials
                self.save(attempt, record)
                self.no_create.discard(attempt['id'])
                try:
                    with self.measure(attempt, 'clone', sample=True):
                        self.cli(install, 'clone', source, name, timeout=remaining(deadline))
                except ValueError:
                    # cli waits for its child, so a failed clone with no installed directory
                    # cannot later publish that destination. A partial clone is quarantined.
                    if (not path.exists() and not path.is_symlink() and
                            name not in self.inventory(install, timeout=remaining(deadline))):
                        self.save(attempt, dict(record, state='absent'))
                    raise
                facts = incarnation(path)
                if any(fact in source_facts for fact in facts):
                    raise ValueError('Tart clone shares writable VM files with baseline')
                path.chmod(0o700)
                fd = os.open(path / OWNER_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'w') as marker:
                    json.dump({'marker': attempt['marker'], 'incarnation': facts}, marker)
                    marker.flush()
                    os.fsync(marker.fileno())
                execution.sync_directory(path)
                self.base.info(install, name, timeout=remaining(deadline))
                record.update(state='owned', incarnation=facts)
                self.save(attempt, record)
                with self.measure(attempt, 'baselineAfterClone', sample=True):
                    if (incarnation(self.base.vm(source)) != source_facts or
                            self.base.inspect(install, source, timeout=remaining(deadline), reuse=True) != attempt['baselineId']):
                        raise ValueError('Tart baseline changed during cloning')
                    if materials:
                        current, _ = self.base.fresh_evidence(source, attempt['profile'], recipe, install, attempt['baselineId'])
                        if current != attempt.get('provisioningId'):
                            raise ValueError('fresh-provisioning evidence changed during cloning')
            self.boot(attempt, record, deadline)
            return tart.plan_id(facts)

    def recorded(self, record, path):
        """The clone's incarnation, as recorded if a restart changed nothing but its volume's device number."""
        facts, earlier = incarnation(path), record['incarnation']
        if (earlier and record.get('volume') and record['volume'] == self.base.volume(path)
                and len({device for device, _ in facts}) == len({device for device, _ in earlier}) == 1
                and [inode for _, inode in facts] == [inode for _, inode in earlier]):
            return earlier
        return facts

    def owned(self, attempt, record):
        path = self.base.vm(attempt['name'])
        facts = self.recorded(record, path)
        identity = tart.plan_id(facts)
        marker = path / OWNER_FILE
        info = marker.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or
                info.st_nlink != 1 or json.loads(marker.read_text()) != {'marker': attempt['marker'], 'incarnation': facts} or
                record['state'] != 'owned' or record['incarnation'] != facts or attempt['identity'] not in (None, identity)):
            raise ValueError('Tart clone ownership or incarnation changed')
        return path, identity

    def state(self, install, name, timeout):
        result = json.loads(self.cli(install, 'get', name, '--format', 'json', timeout=timeout))
        state = result.get('State')
        if (result.get('OS') != 'darwin' or state not in ('running', 'stopped') or
                result.get('Running') is not (state == 'running')):
            raise ValueError('Tart cannot establish clone state')
        return state

    def observe(self, attempt, *, timeout):
        self.private_directory(self.base.storage)
        self.private_directory(self.base.vms)
        record = self.record(attempt)
        path = self.base.vm(attempt['name'])
        if record and record['state'] == 'creating': raise ValueError('interrupted Tart allocation is uncertain')
        if not path.exists() and not path.is_symlink():
            if record is None and (attempt['identity'] is not None or attempt['id'] not in self.no_create):
                raise ValueError('Tart allocation record is missing; exact absence is unconfirmed')
            if record and attempt['name'] in self.inventory(self.current_tool(record), timeout=timeout):
                raise ValueError('Tart still lists the attempt clone')
            if record and record['incarnation']:
                for entry in self.base.vms.iterdir():
                    # Its device number may differ after a restart. The inode alone is reason enough to refuse.
                    if entry.lstat().st_ino == record['incarnation'][0][1]:
                        raise ValueError('owned Tart clone was renamed')
            if record and record['state'] == 'owned':
                # Only the provider's completed remove can confirm absence. An external
                # rename or move outside the inventory is otherwise ambiguous.
                raise ValueError('owned Tart clone disappeared outside confirmed removal')
            return {'state': 'absent', 'name': attempt['name'], 'marker': attempt['marker'],
                    'identity': attempt['identity'], 'quiescent': True}
        if not record: raise ValueError('Tart clone has no ownership record')
        _, identity = self.owned(attempt, record)
        state = self.state(self.current_tool(record), attempt['name'], timeout)
        launch = record.get('launch')
        if launch and launch['boot'] == host.environment_supervisor()['boot']:
            if launch['pending'] or state == 'stopped' and host.supervisor_alive(launch) is not False:
                raise ValueError('Tart launch cannot be confirmed quiescent')
        return {'state': state, 'name': attempt['name'],
                'marker': attempt['marker'], 'identity': identity, 'quiescent': True}

    def guest_command(self, attempt, record, args, *, interactive=False):
        path, _ = self.owned(attempt, record)
        info = (path / 'control.sock').lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or path.stat().st_mode & 0o077):
            raise ValueError('Tart private guest control socket is unavailable')
        install = self.current_tool(record)
        return [install['executable'], 'exec', *(['-i'] if interactive else []), attempt['name'], *args]

    def guest(self, attempt, record, args, *, timeout, data=b'', canceled=lambda: False, interactive=False, on_output=None):
        return wire.call(self.guest_command(attempt, record, args, interactive=interactive), data=data, timeout=timeout,
                         canceled=canceled, env=self.environment(), on_output=on_output)

    def environment(self):
        return {'HOME': str(self.base.home), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin',
                'TART_HOME': str(self.base.storage), 'TART_NO_AUTO_PRUNE': ''}

    def verify_guest(self, attempt, record, deadline):
        recipe = record['recipe']
        def read(*args, timeout=ANSWER_LIMIT):
            try: result = self.guest(attempt, record, args, timeout=patience(timeout, deadline), canceled=processes.requested)
            except TimeoutError: raise TimeoutError(f'the Tart guest did not answer {Path(args[0]).name}: interrupted or timed out') from None
            if result.returncode:
                if 'baseline-probe' in args[1:]: raise ValueError(tart_runner.refusal(result.stderr))
                raise ValueError('approved Tart guest runner or tool unavailable')
            return result.stdout.decode().strip()
        uid = read('/usr/bin/id', '-u')
        groups = read('/usr/bin/id', '-Gn').split()
        if not uid.isdecimal() or int(uid) < 501 or not groups or {'admin', 'wheel'} & set(groups):
            raise ValueError('Tart guest agent must run as the approved standard test identity')
        if 'desktop' in recipe and int(uid) != recipe['desktop']['uid']:
            raise ValueError('Tart guest agent differs from the dedicated console login')
        if (read('/usr/bin/sw_vers', '-buildVersion') != recipe['osBuild'] or
                read('/usr/bin/sw_vers', '-productVersion').removesuffix('.0') != recipe['contract']['os'][6:].removesuffix('.0')):
            raise ValueError('Tart guest OS or build differs')
        if not read('/usr/bin/shasum', '-a', '256', recipe['runnerPath']).startswith(recipe['runnerSha256'] + ' '):
            raise ValueError('Tart guest runner digest differs')
        if recipe['runnerVersion'] in tart_runner.PACKAGED_RUNNER_VERSIONS:
            tart_runner.check_executable(read, recipe['runnerPath'])
        if 'desktopService' in recipe:
            def endpoint(args, *, data, timeout, interactive, restoring):
                return self.guest(attempt, record, args, data=data, timeout=patience(timeout, deadline),
                                  interactive=True, canceled=processes.requested)
            desktop_status = tart_desktop_service.verify_guest(recipe, endpoint)
            record['desktopStartingConditions'] = desktop_status['startingConditions']
            self.save(attempt, record)
        xcode = read(recipe['xcodePath'] + '/Contents/Developer/usr/bin/xcodebuild', '-version').splitlines()
        if ('Build version ' + recipe['xcodeBuild'] not in xcode or
                'Xcode ' + recipe['contract']['toolchain'].removeprefix('xcode-') not in xcode):
            raise ValueError('Tart guest developer tools differ')
        if host.environment_mode(recipe['contract']) == host.FRESH_MODE:
            python = self.base.check_bootstrap(read, record, recipe)
            if 'pickerArtifact' in recipe:
                tart_picker.verify_guest(read, recipe['pickerArtifact'], python)
            record['freshObservations'] = tart_runner.read_fresh(read, recipe)
            self.save(attempt, record)
            return
        if 'pickerArtifact' in recipe:
            python = self.base.check_bootstrap(read, record, recipe)
            tart_picker.verify_guest(read, recipe['pickerArtifact'], python)
        expected = tart_probe.expected_fields(recipe, network=recipe['contract']['network'])
        observed = json.loads(read(recipe['runnerPath'], 'baseline-probe'))
        if 'desktop' in recipe and isinstance(observed, dict) and (
                observed.get('prompt') is not None or observed.get('guiGrants') != recipe['guiGrants']):
            error = guest_desktop.PermissionPrompt(observed.get('prompt'), recipe['desktop']['mode'] == 'picker')
            print(f'queuekeeper: {error}', file=sys.stderr, flush=True)
            raise error
        if not tart_probe.meets(observed, expected):
            raise ValueError('Tart guest integrations, network or test identity probe failed')
        if read(*tart_runner.GUEST_PYTHON, '-c',
                'import sys; print(sys.version_info >= (3, 14))') != 'True':
            raise ValueError('Tart guest needs Python 3.14 or newer')

    def boot(self, attempt, record, deadline):
        with self.measure(attempt, 'bootAndReadiness', sample=True):
            self.owned(attempt, record)
            install = self.current_tool(record)
            if self.state(install, attempt['name'], remaining(deadline)) != 'stopped':
                raise ValueError('Tart clone must be stopped before boot')
            # A connected datagram endpoint with its peer never used as a network bridge:
            # no NAT, IP transport, host shares, clipboard, audio or USB.
            left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.links[attempt['id']] = (left, right)
            record['launch'] = {'boot': host.environment_supervisor()['boot'], 'pending': True}
            self.save(attempt, record)
            try:
                child = subprocess.Popen([install['executable'], 'run', attempt['name'], *FLAGS, '--net-fd', str(left.fileno())],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         env=self.environment(), pass_fds=(left.fileno(),), start_new_session=True)
            except OSError:
                record.pop('launch')
                self.save(attempt, record)
                raise
            self.children[attempt['id']] = child
            record['launch'].update(pending=False, pid=child.pid, start=host.kernel_start(child.pid, precise=True))
            self.save(attempt, record)
            boot_deadline = min(deadline, time.monotonic() + waiting.stretched(BOOT_LIMIT))
            challenge = os.urandom(16).hex()
            try:
                with self.measure(attempt, 'bootControlReady', sample=True):
                    while not processes.requested() and child.poll() is None and time.monotonic() < boot_deadline:
                        try:
                            found = self.guest(attempt, record, ['/bin/echo', challenge], timeout=min(5, remaining(boot_deadline)), canceled=processes.requested)
                            if found.returncode == 0 and found.stdout.decode().strip() == challenge: break
                        except (OSError, ValueError, TimeoutError): pass
                        time.sleep(0.2)
                    else: raise TimeoutError('Tart boot or private guest control socket not confirmed')
                with self.measure(attempt, 'guestReadiness', sample=True):
                    self.verify_guest(attempt, record, deadline)
            except Exception:
                # A launch can still be acquiring Tart's VM lock. Reap the exact child
                # before normal recovery observes and removes the clone.
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                raise

    def desktop(self, attempt, record, deadline, canceled):
        def endpoint(args, *, data, timeout, interactive, restoring):
            if not restoring:
                registry = self.registry.read()
                item = self.registry.find(registry, ('tart', attempt['profile']))
                current = registry['attempts'].get(attempt['id'])
                if (not current or current['owner'] != attempt['owner'] or current['revision'] != attempt['revision']
                        or current['lease'] != attempt['lease'] or not item
                        or item['leases'].get(attempt['lease']) != 'active' or canceled()):
                    raise ValueError('guest desktop lost its parent admission')
            return self.guest(attempt, record, args, data=data, timeout=timeout, interactive=interactive,
                              canceled=(lambda: False) if restoring else canceled)
        return guest_desktop.Desktop(record['recipe'], attempt['id'], endpoint, deadline, lease=record.get('desktopLease'))

    @contextlib.contextmanager
    def console(self, attempt, record, deadline, canceled):
        desktop = self.desktop(attempt, record, deadline, canceled)
        if 'desktopService' in record['recipe']:
            tart_desktop_service.open_target(record['recipe'], desktop.guest, seconds=patience(120, deadline))
        record['desktopLease'] = desktop.binding['lease']
        self.save(attempt, record)
        try:
            with desktop.guarded():
                yield desktop
        except guest_desktop.PermissionPrompt as error:
            print(f'queuekeeper: {error}', file=sys.stderr, flush=True)
            raise
        finally:
            if desktop.restored:
                del record['desktopLease']
                self.save(attempt, record)

    def run_workload(self, attempt, workload, *, timeout, canceled, emit):
        with self.measure(attempt, 'workloadTransport', sample=True):
            deadline = time.monotonic() + timeout
            record = self.record(attempt)
            self.owned(attempt, record)
            child = self.children.get(attempt['id'])
            if canceled() or child is None or child.poll() is not None:
                raise ValueError('Tart clone supervisor stopped before workload')
            if 'desktop' in record['recipe']:
                if self.desktop_protocol != guest_desktop.protocol(record['recipe']):
                    raise ValueError('no verified guest desktop executor')
                with self.console(attempt, record, deadline, canceled) as desktop:
                    return self.run_guest(attempt, record, workload, deadline, canceled, emit, child, desktop)
            if self.grant is None: return self.run_guest(attempt, record, workload, deadline, canceled, emit, child)
            grant, self.grant = self.grant, None
            with self.relay(attempt, record, grant, deadline) as relay:
                return self.run_guest(attempt, record, workload, deadline,
                                      lambda: canceled() or not relay.alive(), emit, child, network=(grant, relay))

    @contextlib.contextmanager
    def relay(self, attempt, record, grant, deadline):
        """The VM's way to the approved hosts, proved to refuse others before any of the workload or a secret is sent."""
        def start(args):
            return subprocess.Popen(self.guest_command(attempt, record, args, interactive=True), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.environment(),
                                    start_new_session=True)
        # The VM was checked without any network (verify_guest). Only now does something answer at the end of its Ethernet.
        relay = tart_relay.Relay(grant.network, start, self.links[attempt['id']][1])
        try: yield relay.open(patience(tart_relay.ADDRESS_LIMIT, deadline))
        finally: relay.close()

    def deliver(self, attempt, record, command, payload, deadline, canceled):
        """Put a large input into the guest in parts, and return the command that reads it from there."""
        path = '/private/tmp/qk-input-' + os.urandom(16).hex()
        for start in range(0, len(payload), INPUT_PART):
            sent = self.guest(attempt, record, ['/bin/sh', '-c', 'umask 077; exec /bin/cat >> "$1"', 'sh', path],
                              timeout=remaining(deadline), data=payload[start:start + INPUT_PART], canceled=canceled, interactive=True)
            if sent.returncode: raise ValueError(f'Tart guest input transfer failed (exit {sent.returncode})')
        # The file is gone before the command starts, so the project cannot read it. exec keeps the command
        # a direct child of the guest agent, which the desktop service checks.
        return ['/bin/sh', '-c', 'exec < "$1" || exit 1; /bin/rm -f "$1" || exit 1; shift; exec "$@"', 'sh', path, *command]

    def run_guest(self, attempt, record, workload, deadline, canceled, emit, child, desktop=None, network=None):
        challenge = os.urandom(16).hex()
        script = Path(__file__).with_name('tart_guest.py').read_text()
        request = {'challenge': challenge, 'attempt': attempt['id'], 'workload': wire.encode(workload),
                   'timeout': max(0.1, remaining(deadline) - 1), 'developer': record['recipe']['xcodePath'] + '/Contents/Developer'}
        # What the guest sends is cleaned before anything here sees, prints or keeps it.
        redactor = None
        if network:
            grant, relay = network
            redactor = guest_network.Redactor(grant.secrets.values())
            request['network'] = {'port': relay.port, 'secrets': {name: wire.bytes_out(value) for name, value in grant.secrets.items()}}
        if desktop:
            request.update(desktop.work(script))
            command = [record['recipe']['runnerPath'], 'desktop-work-v1']
        else:
            command = [*tart_runner.GUEST_PYTHON, '-c', script]
        payload = wire.pack(guest_desktop.signed_request(record['recipe'], request) if desktop else request)
        pending = bytearray()
        partial = bytearray()
        final = None
        decoders = {stream: codecs.getincrementaldecoder('utf-8')(errors='replace') for stream in ('stdout', 'stderr')}

        def give(channel, chunk):
            partial.extend(chunk)
            text = decoders[channel].decode(chunk)
            if text or not redactor: emit({'stream': channel, 'text': text})

        def frames(stream, data):
            nonlocal final
            if stream != 'stdout': return  # local Tart diagnostics are not authenticated guest output
            pending.extend(data)
            while (end := pending.find(b'\n')) >= 0:
                frame = json.loads(pending[:end])
                if desktop:
                    try:
                        frame = guest_desktop.signed_reply(record['recipe'], frame)
                    except guest_desktop.WorkNotQuiescent as refusal:
                        # The receiver prints only plain ValueError messages.
                        raise ValueError(str(refusal)) from refusal
                del pending[:end + 1]
                if (final is not None or frame.get('challenge') != challenge or frame.get('attempt') != attempt['id']):
                    raise ValueError('Tart guest sent an unbound output frame')
                if desktop and frame.get('prompt') is not None:
                    raise guest_desktop.PermissionPrompt(frame['prompt'], desktop.mode == 'picker')
                if 'stream' not in frame:
                    final = frame
                    continue
                channel = frame['stream']
                if channel not in decoders: raise ValueError('Tart guest sent an invalid output stream')
                chunk = wire.bytes_in(frame['data'])
                if len(partial) + len(chunk) > execution.MAX_EXPORT:
                    raise ValueError('Tart guest output exceeded its limit')
                give(channel, redactor.feed(channel, chunk) if redactor else chunk)

        def valid_result():
            return (final is not None and final.get('workload') == workload.identity() and
                    type(final.get('exitCode')) is int and 0 <= final['exitCode'] < 256)

        try:
            if len(payload) > INPUT_PART:
                command = self.deliver(attempt, record, command, payload, deadline, canceled)
                payload = b''
            found = self.guest(attempt, record, command, timeout=remaining(deadline),
                               data=payload, canceled=canceled, interactive=True, on_output=frames)
            if child.poll() is not None: raise ValueError('the Tart guest stopped while it ran the workload')
            if found.returncode: raise ValueError(f'Tart guest workload transport failed (exit {found.returncode})')
            if pending or not valid_result():
                raise ValueError('Tart guest sent a stale or invalid result')
            guest_seconds = final.get('guestSeconds')
            if isinstance(guest_seconds, dict) and attempt['id'] in self.measurements:
                reported = {key: guest_seconds[key] for key in ('staging', 'workload', 'collection')
                            if type(guest_seconds.get(key)) in (int, float) and 0 <= guest_seconds[key] <= 86400}
                if reported:
                    self.measurements[attempt['id']]['guestSeconds'] = reported
            if desktop:
                desktop.finished(request, final['exitCode'])
            if redactor:
                for channel in decoders: give(channel, redactor.rest(channel))
            for channel, decoder in decoders.items():
                emitted = decoder.decode(b'', final=True)
                if emitted: emit({'stream': channel, 'text': emitted})
            files = {name: wire.bytes_in(value) for name, value in final['files'].items()}
            if redactor:
                files = {name: redactor.clean(value) for name, value in files.items()}
                said = relay.proxy.summary()
                emit({'stream': 'stdout', 'text': said})
                if 'run.log' in files: files['run.log'] += said.encode()
                else: partial.extend(said.encode())
            # An inner CLI failure can occur before it creates any lane
            # artifacts. Retain its authenticated bounded output for diagnosis
            # without manufacturing a source receipt or a test verdict.
            if (partial and not {"source.json", "run.log", "compile.log"} & files.keys()
                    and sum(map(len, files.values())) + len(partial) <= execution.MAX_EXPORT):
                files["run.log"] = bytes(partial)
            evidence = {'attempt': attempt['id'], 'workload': workload.identity(), 'files': files}
            # Retain the bytes before the journal's collecting transition, including
            # across a supervisor restart after the command has returned.
            execution.retain(attempt, workload.identity(), evidence)
        except Exception as error:
            # Only a signed cleanup refusal following a bound result can supply
            # a lane log. Never retain the receipt from an abandoned command.
            if isinstance(error.__cause__, guest_desktop.WorkNotQuiescent) and valid_result():
                files = final.get('files')
                if isinstance(files, dict) and isinstance(files.get('run.log'), str):
                    with contextlib.suppress(ValueError):
                        log = wire.bytes_in(files['run.log'])
                        if redactor: log = redactor.clean(log)
                        if log and len(log) <= execution.MAX_EXPORT:
                            partial[:] = log
            if redactor:
                for channel in decoders: partial.extend(redactor.rest(channel))
                partial.extend(relay.proxy.summary().encode())
            if partial:
                evidence = {'attempt': attempt['id'], 'workload': workload.identity(), 'files': {'run.log': bytes(partial[:execution.MAX_EXPORT])}}
                execution.retain(attempt, workload.identity(), evidence)
            raise
        return {'exitCode': final['exitCode']}

    def collect(self, attempt, *, timeout):
        """Doctor probes have no project artifacts; the host journal records their measurement."""
        self.owned(attempt, self.record(attempt))
        return {'complete': True}

    def probe(self, attempt, *, timeout):
        record = self.record(attempt)
        self.owned(attempt, record)
        deadline = time.monotonic() + timeout
        self.verify_guest(attempt, record, deadline)
        facts = {}
        if attempt['contract']['gui']:
            if 'desktop' not in record['recipe']: raise ValueError('unqualified guest desktop')
            try:
                with self.console(attempt, record, deadline, processes.requested) as desktop:
                    desktop.probe_launcher()
                    facts = {'desktopVerified': True, 'captureVerified': desktop.mode != 'picker',
                             'pickerVerified': desktop.mode == 'picker'}
            except guest_desktop.PermissionPrompt:
                from queuekeeper.environment_doctor import ProbeRefusal
                raise ProbeRefusal('pending-approval') from None
        if host.environment_mode(attempt['contract']) == host.FRESH_MODE:
            facts.update(mode=host.FRESH_MODE, provisioningId=attempt['provisioningId'],
                         unknownGuestFacts=list(host.UNKNOWN_FRESH_FACTS))
        else:
            facts['privacyVerified'] = True
        return {'identity': attempt['identity'], 'runnerIdentity': attempt['marker'], 'contract': attempt['contract'],
                'toolVersion': record['installation']['version'], 'standardUser': True, 'noHostShares': True,
                'networkEnforced': True, **facts}

    def collect_workload(self, attempt, *, timeout):
        with self.measure(attempt, 'collection', sample=True):
            record = self.record(attempt)
            deadline = time.monotonic() + timeout
            if record.get('desktopLease'):
                # A supervisor may have died between reserve and restoration. Even a disconnected
                # or refusing runner cannot prevent removal of the exact disposable clone.
                with contextlib.suppress(Exception):
                    self.desktop(attempt, record, deadline, processes.requested).restore()
            with self.measure(attempt, 'stop', sample=True):
                self.stop(attempt, record, deadline)
            directory = host.admission_directory() / 'environment-evidence' / attempt['id']
            if directory.is_dir():
                files = execution.collect_files(directory, root=directory.parent)
                return {'attempt': attempt['id'], 'workload': attempt['workload'], 'files': files}
            if attempt['commandResult'] is not None: raise ValueError('Tart workload artifact transfer was not confirmed')
            # An abandoned attempt can have no result. Preserve the fact in the common
            # journal and dispose the guest; no command verdict may follow.
            return {'attempt': attempt['id'], 'workload': attempt['workload'], 'files': {}}

    def stop(self, attempt, record, deadline):
        self.owned(attempt, record)
        install = self.current_tool(record)
        if self.state(install, attempt['name'], remaining(deadline)) == 'running':
            self.owned(attempt, record)
            self.cli(install, 'stop', attempt['name'], timeout=remaining(deadline))
        child = self.children.pop(attempt['id'], None)
        if child is not None: child.wait(timeout=remaining(deadline))
        launch = record.get('launch')
        if launch and not launch['pending']:
            while host.supervisor_alive(launch) is not False:
                time.sleep(min(0.2, remaining(deadline)))
        if self.state(install, attempt['name'], remaining(deadline)) != 'stopped':
            raise ValueError('Tart clone still running')
        for link in self.links.pop(attempt['id'], ()): link.close()
        return install

    def dispose(self, attempt, *, timeout):
        with self.measure(attempt, 'disposal', sample=True):
            deadline = time.monotonic() + timeout
            record = self.record(attempt)
            install = self.stop(attempt, record, deadline)
            path, _ = self.owned(attempt, record)
            self.cli(install, 'delete', attempt['name'], timeout=remaining(deadline))
            if (path.exists() or path.is_symlink() or
                    attempt['name'] in self.inventory(install, timeout=remaining(deadline))):
                raise ValueError('Tart clone removal is uncertain')
            self.save(attempt, dict(record, state='absent'))
