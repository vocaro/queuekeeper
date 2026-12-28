"""Provider-neutral, host-owned isolated attempt lifecycle.

A trusted provider must bound each operation by its timeout, including its helpers. Its
observe operation must fence outstanding mutations and report whether creation or removal
can still take effect. Its run, collect and dispose operations must compare the recorded marker
and concrete incarnation atomically with acting on it; a name, PID or UID alone is insufficient.
The marker is random and private to this attempt. Providers unable to establish these facts
must report uncertainty. Create must also compare the registered baseline incarnation.
No provider is installed or selected by this module.
"""
from copy import deepcopy
import time

from . import offload_host as host
from .processes import Unconfirmed


class Attempt:
    def __init__(self, registry, record):
        self.registry, self.record = registry, record

    def advance(self, state, detail, **fields):
        performance = getattr(self.registry.adapter, "performance", None)
        if self.record["provider"] == "tart" and callable(performance):
            measured = performance(self.record)
            if isinstance(measured, dict) and measured:
                fields["vmPerformance"] = measured
        self.record = self.registry.transition_attempt(self.record, state, detail, **fields)
        return self.record

    def begin(self, *, workload=None):
        if self.record["state"] != "reserved": raise ValueError("environment attempt is not reserved")
        self.advance("preparing", "creation intent recorded", **({"workload": workload} if workload is not None else {}))

    def call(self, operation, timeout):
        if self.registry.adapter is None: raise ValueError("environment provider unavailable")
        if not 0 < timeout <= 86400: raise ValueError("give a bounded environment operation timeout")
        # A provider receives the immutable facts and a finite deadline, never the journal writer.
        started = time.monotonic()
        result = getattr(self.registry.adapter, operation)(deepcopy(self.record), timeout=timeout)
        if time.monotonic() - started > timeout:
            raise TimeoutError(f"environment provider {operation} exceeded its timeout")
        return result

    def observation(self, timeout):
        """Prove quiescent absence or ownership of an exact resource incarnation."""
        found = self.call("observe", timeout)
        if not isinstance(found, dict) or found.get("quiescent") is not True:
            raise ValueError("provider cannot confirm a quiescent environment")
        if found.get("state") == "absent":
            # The provider must identify the search it completed, including the incarnation if known.
            if not (found.get("marker") == self.record["marker"] and found.get("name") == self.record["name"]
                    and "identity" in found and found["identity"] == self.record["identity"]):
                raise ValueError("provider did not confirm the exact environment is absent")
            return None
        identity = found.get("identity")
        if not (found.get("state") in ("stopped", "running") and found.get("marker") == self.record["marker"]
                and found.get("name") == self.record["name"] and isinstance(identity, str) and identity
                and identity not in (self.record["baselineId"], self.record["source"], self.record["name"])
                and self.record["identity"] in (None, identity)):
            raise ValueError("provider cannot establish the exact environment ownership")
        return identity

    def prepare(self, timeout, *, workload=None):
        self.begin(workload=workload)
        try:
            identity = self.call("create", timeout)
            if not isinstance(identity, str) or not identity or identity in (
                    self.record["baselineId"], self.record["source"], self.record["name"]):
                raise ValueError("provider did not establish a concrete environment identity")
            self.advance("preparing", "provider returned resource identity", identity=identity)
            if self.observation(timeout) != identity: raise ValueError("created environment cannot be confirmed")
            self.advance("ready", "provider confirmed resource ownership")
        except Exception:
            self.advance("quarantined", "creation or verification unconfirmed", owner=None)
            raise

    def run(self, timeout):
        if self.record["state"] != "ready": raise ValueError("environment attempt is not ready")
        self.advance("running", "command intent recorded")
        try:
            if self.observation(timeout) != self.record["identity"]: raise ValueError("environment is missing")
            result = self.call("run", timeout)
            if not isinstance(result, dict) or type(result.get("exitCode")) is not int:
                raise ValueError("provider did not return a command result")
            self.advance("collecting", "command result recorded", commandResult={"exitCode": result["exitCode"]})
        except Exception:
            self.advance("quarantined", "command outcome unconfirmed", owner=None)
            raise

    def dispose(self, timeout, *, abandoned=False):
        """Normal teardown and recovery use this same procedure. A pass is published only at release."""
        state = self.record["state"]
        if state == "released": return self.record
        if self.record["owner"] is None: raise ValueError("environment attempt needs a current supervisor")
        if state == "reserved":
            # Intent to create was never committed. There cannot have been a provider mutation.
            return self.advance("released", "unused reservation released", owner=None)
        try:
            self.advance("collecting", "recovery started" if abandoned else "teardown started")
            identity = self.observation(timeout)
            if identity is not None:
                if self.record["identity"] is None:
                    self.advance("collecting", "recovered resource identity", identity=identity)
                evidence = self.record["evidence"]
                if evidence is None:
                    evidence = self.call("collect", timeout)
                    if not isinstance(evidence, dict) or evidence.get("complete") is not True:
                        raise ValueError("provider did not confirm evidence collection")
                self.advance("disposing", "evidence recorded; disposal intent recorded", evidence=evidence)
                # The provider must compare identity and marker again at the point of removal.
                self.call("dispose", timeout)
                self.advance("disposing", "provider disposal returned")
                if self.observation(timeout) is not None: raise ValueError("exact environment is still present")
            elif self.record["evidence"] is None:
                # An interrupted create can leave nothing. Missing evidence rules out a verdict.
                abandoned = True
            evidence = self.record["evidence"]
            result = self.record["commandResult"] if not abandoned and evidence and evidence.get("valid", True) else None
            return self.advance("released", "provider confirmed resource is absent", owner=None,
                                result=result, absenceConfirmed=True)
        except Exception:
            self.advance("quarantined", "evidence or disposal unconfirmed", owner=None)
            raise Unconfirmed("environment teardown is unconfirmed; the host reservation remains held") from None

    def abandon(self):
        """Admission ended without a verified disposal. Preserve charge and allow recovery to take over."""
        if self.record["state"] == "reserved": self.dispose(1)
        elif self.record["state"] != "released" and self.record["owner"] is not None:
            self.advance("quarantined", "admission ended without confirmed disposal", owner=None)


def recover(registry, identifier, *, timeout=60):
    """Host-side entry point for doctor and other recovery callers. Repeated calls are safe."""
    record = registry.attempt(identifier)
    if record is None: raise ValueError("no such environment attempt")
    if record["state"] == "released": return record
    if record.get("workload"):
        from .isolated_execution import ExecutionAdapter, provider_for
        backend = registry.adapter or provider_for(record["provider"])
        if backend is not None and not isinstance(backend, ExecutionAdapter):
            registry = host.EnvironmentRegistry(parent=registry.parent, adapter=ExecutionAdapter(backend))
    owner = registry.recover_owner(record, host.environment_supervisor())
    return Attempt(registry, owner).dispose(timeout, abandoned=True)


def charge_words(kind, record):
    """A record that keeps its host reservation (offload_host.environment_charges), as the doctor's warnings and a
    refused admission name it."""
    if kind == "baselineSetup": return f"baseline setup ({record['profile']}) retains its host reservation"
    return (f"environment attempt {record['id']} ({record['profile']}) is {record['state']}; "
            "its reservation remains charged")


def recovery_command(kind, record):
    """The command that recovers such a record once its supervisor is gone, to run on the Mac that holds it."""
    if kind == "baselineSetup": return f"qk farm vm setup {record['profile']} --host here --recover-setup --plan"
    return (f"qk doctor --isolation --host here --provider {record['provider']} "
            f"--profile {record['profile']} --repair")


def doctor(registry, *, repair=False):
    """Report unresolved attempts; an opted-in provider uses the ordinary disposal path for repair."""
    warnings = []
    data = registry.read()
    for setup in data.get("baselineSetups", {}).values():
        if host.supervisor_alive(setup["owner"]) is not True:
            warnings.append(f"{charge_words('baselineSetup', setup)}; {recovery_command('baselineSetup', setup)}")
    for item in data.get("attempts", {}).values():
        if item["state"] == "released": continue
        owner = item["owner"]
        live = host.supervisor_alive(owner) if owner is not None else False
        if live is True: continue
        if repair and live is False and (registry.adapter is not None or item["state"] == "reserved"):
            try:
                recover(registry, item["id"])
                continue
            except (ValueError, Unconfirmed, OSError):
                pass
        warnings.append(f"{charge_words('attempt', item)} pending confirmed recovery; "
                        f"{recovery_command('attempt', item)}")
    return warnings


def doctor_warnings(*, repair=False):
    directory = host.admission_directory()
    if not any((directory / name).exists() for name in (host.ENVIRONMENTS, host.ENVIRONMENT_ATTEMPT_MARKER,
                                                        host.BASELINE_SETUP_MARKER)):
        return []
    try:
        if repair:
            try: host.environment_operator()
            except ValueError: repair = False
        return doctor(host.EnvironmentRegistry(), repair=repair)
    except (OSError, ValueError) as error:
        return [f"environment recovery: {error}"]
