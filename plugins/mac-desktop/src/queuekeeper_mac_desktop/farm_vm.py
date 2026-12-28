"""The operator's `qk farm vm setup` and `license`. The core loads this file from its own toolkit before any project's
plugins (queuekeeper.providers.vm_setup); no project or project plugin participates."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

# checkout stays bound here for the callers that patch farm_vm.checkout.
from queuekeeper import checkout, offload_host, processes, providers, remote


VERSION = 1


def arguments(actions):
    setup = actions.add_parser("setup", help="discover Tart or explicitly install a reviewed release on one Mac")
    setup.add_argument("profile")
    setup.add_argument("--host", required=True, help="a farm Mac or here")
    setup.add_argument("--network", choices=("none",), help="a VM has no network")
    setup.add_argument("--install-tart", action="store_true", help="permit installation when no compatible copy exists")
    source = setup.add_mutually_exclusive_group()
    source.add_argument("--from-ipsw", choices=("latest", "approved"), help="prepare an approved restore image")
    source.add_argument("--from-template", metavar="BASE", help="qualify an approved stopped local template")
    source.add_argument("--prepare-template", metavar="BASE", help="make an independent managed candidate for attended preparation")
    source.add_argument("--prepare-bootstrap", metavar="BASE", help="attended disconnected boot with approved offline tools")
    source.add_argument("--prepare-runner", metavar="BASE", help="stage the pinned CLI runner into a managed candidate")
    source.add_argument("--confirm-identity", metavar="BASE", help="record the volume of a managed candidate whose files match its older record")
    source.add_argument("--delete-candidate", metavar="BASE", help="delete a managed candidate that nothing uses, with its record, passwords and staging")
    source.add_argument("--recover-setup", action="store_true", help="stop what an interrupted setup left running and release its Mac")
    setup.add_argument("--quarantine-interrupted", action="store_true", help="preserve an interrupted legacy candidate and staging unqualified after a proved restart")
    setup.add_argument("--parent-id", help=argparse.SUPPRESS)
    setup.add_argument("--on-desktop", action="store_true", help=argparse.SUPPRESS)
    phase = setup.add_mutually_exclusive_group(required=True)
    phase.add_argument("--plan", action="store_true", help="read discovery and the plan without installing anything")
    phase.add_argument("--apply", metavar="PLAN_ID", help="apply the exact plan previously reviewed")
    accept = actions.add_parser("license", help="accept the license of a profile's approved Xcode once, for every VM made with it")
    accept.add_argument("profile")
    accept.add_argument("--host", required=True, help="a farm Mac or here")
    accept.add_argument("--parent-id", help=argparse.SUPPRESS)
    record = accept.add_mutually_exclusive_group()
    record.add_argument("--show", action="store_true", help="only say which Xcode it is and whether its license is accepted")
    record.add_argument("--record", metavar="SHA256", help=argparse.SUPPRESS)


def setup(mac, args):
    offload_host.environment_operator()
    if not mac.get("id"): raise ValueError(f"cannot confirm {mac['name']}'s hardware UUID")
    offload_host.environment_key("tart", args.profile)
    if args.parent_id is not None and args.parent_id != mac["id"]:
        raise ValueError("the receiving Mac did not confirm the requested hardware UUID")
    if getattr(args, "quarantine_interrupted", False) and not args.recover_setup:
        raise ValueError("--quarantine-interrupted requires --recover-setup")
    if (args.from_ipsw is not None or args.from_template is not None or args.prepare_template is not None
            or args.prepare_runner is not None or args.prepare_bootstrap is not None or args.recover_setup
            or getattr(args, "confirm_identity", None) is not None or getattr(args, "delete_candidate", None) is not None):
        if args.install_tart: raise ValueError("prepare Tart separately before guest setup")
        return baseline_setup(mac, args)
    args.network = args.network or "none"
    # Use the toolkit's own optional provider program, never a project module or request-supplied path.
    try:
        program = providers.tart_setup_program()
    except ModuleNotFoundError as error:
        raise ValueError(f"Tart setup needs Queuekeeper's Mac desktop provider: {error}") from None
    if program is None: raise ValueError("this toolkit has no Tart setup provider")
    request = {"version": VERSION, "parentId": mac["id"], "profile": args.profile, "network": args.network,
               "install": args.install_tart, "planId": args.apply}
    timeout = 1800 if args.apply else 180
    if mac["ssh"]:
        found = remote.ask(mac["ssh"], request, timeout=timeout, program=program)
    else:
        try:
            # It imports the standard library only, so no inherited import path may stand in for any of it.
            result = subprocess.run([sys.executable, str(program), json.dumps(request)], stdin=subprocess.DEVNULL,
                                    env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
                                    capture_output=True, text=True, timeout=timeout, check=True)
            found = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError("Tart setup did not confirm an outcome; review a fresh --plan") from None
    if isinstance(found, dict) and found.get("error"):
        raise ValueError(f"{mac['name']}: {found['error']}")
    if not (isinstance(found, dict) and found.get("version") == VERSION and found.get("parentId") == mac["id"] and
            found.get("profile") == args.profile and found.get("network") == args.network and
            found.get("installRequested") is args.install_tart and found.get("action") in
            ("use-existing", "install", "manual", "disabled", "unavailable") and isinstance(found.get("planId"), str)):
        raise ValueError(f"{mac['name']} did not confirm the Tart setup request")
    print(json.dumps(found, indent=2))
    return 0 if found["action"] == "use-existing" or args.apply is None else 2


XCODE_LICENSE = "https://www.apple.com/legal/sla/docs/xcode.pdf"


def license_facts(mac, args, record=None):
    """The profile's approved Xcode and whether its license is accepted, as the Mac that holds it says."""
    if mac["ssh"]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            remote.toolkit_qk(mac["ssh"], ["farm", "vm", "license", args.profile, "--host", "here", "--parent-id", mac["id"],
                                           *(["--record", record] if record else ["--show"])], timeout=600)
        said = output.getvalue()
    else:
        try:
            paths = providers.child_path()
        except ModuleNotFoundError as error:
            raise ValueError(f"guest setup needs Queuekeeper's Mac desktop provider: {error}") from None
        said = subprocess.run(providers.tart_baseline_command({"xcodeLicense": args.profile, "record": record}), cwd="/",
                              env={**os.environ, "PYTHONPATH": paths}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=600).stdout
    # A login shell may print words of its own first.
    try: found = json.loads(said[said.index("{"):])
    except ValueError: found = None
    if isinstance(found, dict) and found.get("error"): raise ValueError(f"{mac['name']}: {found['error']}")
    if (not isinstance(found, dict) or not isinstance(found.get("accepted"), bool)
            or not all(isinstance(found.get(key), str) for key in ("xcodeBuild", "xcodeSha256"))):
        raise ValueError(f"{mac['name']} did not say which Xcode the profile uses")
    return found


def license(mac, args):
    """The owner accepts one Xcode archive's license, at a terminal, for every VM later made from that archive."""
    offload_host.environment_operator()
    if not mac.get("id"): raise ValueError(f"cannot confirm {mac['name']}'s hardware UUID")
    if args.parent_id is not None and args.parent_id != mac["id"]:
        raise ValueError("the receiving Mac did not confirm the requested hardware UUID")
    if args.show or args.record:
        print(json.dumps(license_facts(mac, args, args.record)))
        return 0
    found = license_facts(mac, args)
    if found["accepted"]:
        print(f"The license of Xcode build {found['xcodeBuild']} is already accepted for VMs on {mac['name']}.")
        return 0
    if not sys.stdin.isatty(): raise ValueError("accept the Xcode license yourself, at a terminal")
    print(f"Xcode build {found['xcodeBuild']}, archive SHA-256 {found['xcodeSha256']}\nIts license: {XCODE_LICENSE}\n"
          f"If you agree to it, Queuekeeper accepts it for you in each VM it makes from this archive on {mac['name']}.\n"
          "Another Xcode release asks again.")
    try: answer = input("Type agree to accept the license, or press Return to cancel: ")
    except EOFError: answer = ""
    if answer.strip().lower() != "agree":
        print("Not accepted; nothing changed.")
        return 1
    if not license_facts(mac, args, found["xcodeSha256"])["accepted"]:
        raise ValueError(f"{mac['name']} did not record the acceptance")
    print("Accepted.")
    return 0


def baseline_setup(mac, args):
    """Guest setup runs with the target's own admission and registry, never the sender's."""
    confirm = getattr(args, "confirm_identity", None)
    delete = getattr(args, "delete_candidate", None)
    template = next((name for name in (args.prepare_bootstrap, args.prepare_runner, args.prepare_template,
                                       args.from_template, confirm, delete) if name is not None), None)
    if template is not None and not offload_host.environment_label(template):
        raise ValueError("give a local Tart template name")
    attended = bool(args.apply) and (args.prepare_bootstrap is not None or args.prepare_runner is not None)
    if getattr(args, "on_desktop", False):
        if mac["ssh"] or not attended: raise ValueError("--on-desktop is only for an attended step on this Mac")
        return on_desktop(mac, args)
    if mac["ssh"]:
        if args.recover_setup:
            source = ["--recover-setup"]
            if getattr(args, "quarantine_interrupted", False): source.append("--quarantine-interrupted")
        elif args.from_ipsw:
            source = ["--from-ipsw", args.from_ipsw]
        elif args.prepare_bootstrap:
            source = ["--prepare-bootstrap", template]
        elif args.prepare_runner:
            source = ["--prepare-runner", template]
        elif confirm:
            source = ["--confirm-identity", template]
        elif delete:
            source = ["--delete-candidate", template]
        elif args.prepare_template:
            source = ["--prepare-template", template]
        else:
            source = ["--from-template", template]
        if args.network is not None: source += ["--network", args.network]
        phase = ["--apply", args.apply] if args.apply else ["--plan"]
        if attended:
            print(f"Starting in Terminal on {mac['name']}'s desktop. If this connection ends, the setup goes on there.",
                  file=sys.stderr, flush=True)
        return remote.toolkit_qk(mac["ssh"], ["farm", "vm", "setup", args.profile, "--host", "here",
                                              "--parent-id", mac["id"], *source, *phase,
                                              *(["--on-desktop"] if attended else [])], timeout=10800)
    try:
        paths = providers.child_path()
    except ModuleNotFoundError as error:
        raise ValueError(f"guest setup needs Queuekeeper's Mac desktop provider: {error}") from None
    request = {"parentId": mac["id"], "profile": args.profile, "ipsw": args.from_ipsw,
               "template": template, "prepare": args.prepare_template is not None, "stage": args.prepare_runner is not None,
               "bootstrap": args.prepare_bootstrap is not None,
               "network": args.network, "recover": args.recover_setup,
               **({"quarantine": True} if getattr(args, "quarantine_interrupted", False) else {}),
               **({"confirm": True} if confirm else {}),
               **({"delete": True} if delete else {}),
               "planId": args.apply}
    # Use the toolkit's provider as a separate process, before any project plugins load.
    command = providers.tart_baseline_command(request)
    environment = {**os.environ, "PYTHONPATH": paths}
    if args.prepare_bootstrap and args.apply:
        # The provider records and settles its own admitted guest processes.
        # Forward terminal interrupts instead of killing it from subprocess.run.
        with processes.forwarding_signals():
            return processes.supervise(command, cwd="/", env=environment, timeout=10800,
                                       kill_after=processes.FOREGROUND_KILL_AFTER)
    result = subprocess.run(command, cwd="/", env=environment, stdin=subprocess.DEVNULL)
    return result.returncode


DESKTOP_WAIT, DESKTOP_POLL = 10700, 2


def on_desktop(mac, args):
    """Run an attended step in Terminal on this Mac's own desktop, for an operator at another Mac, and follow it.
    The step is the ordinary --host here command, with every check it makes at the console. Terminal owns it, not
    the connection that asked: a lost connection leaves it running, where stopping it could strand the guest."""
    from queuekeeper import farm_restart
    seen = farm_restart.console()
    if seen["state"] != "unlocked" or seen["uid"] != os.getuid():
        if args.prepare_runner is not None:
            # Only a desktop profile's stage needs the console, and that one refuses without it.
            args.on_desktop = False
            return baseline_setup(mac, args)
        raise ValueError(f"log into {mac['name']} as this account and unlock its screen, then repeat the command")
    step = (["--prepare-bootstrap", args.prepare_bootstrap] if args.prepare_bootstrap is not None
            else ["--prepare-runner", args.prepare_runner])
    if args.network is not None: step += ["--network", args.network]
    launcher = checkout.ROOT / "bin" / "qk"
    command = shlex.join([sys.executable, str(launcher), "farm", "vm", "setup", args.profile, "--host", "here",
                          "--parent-id", mac["id"], *step, "--apply", args.apply])
    # Kept afterwards: it holds the step's output, which a lost connection would otherwise lose.
    folder = Path(tempfile.mkdtemp(prefix="qk-vm-setup-"))
    log, status, script = folder / "output.log", folder / "status", folder / "Queuekeeper VM setup.command"
    script.write_text(f"""#!/bin/bash
cd /
{command} 2>&1 | /usr/bin/tee {shlex.quote(str(log))}
code=${{PIPESTATUS[0]}}
echo "$code" > {shlex.quote(str(status) + ".new")}
/bin/mv {shlex.quote(str(status) + ".new")} {shlex.quote(str(status))}
echo "Queuekeeper VM setup ended with exit status $code. You can close this window."
""")
    script.chmod(0o700)
    # In the background: a foreground run that is still measuring keeps the screen until this step is admitted.
    subprocess.run(["/usr/bin/open", "-g", "-a", "Terminal", str(script)], check=True, timeout=30,
                   stdin=subprocess.DEVNULL, capture_output=True)
    deadline = time.monotonic() + DESKTOP_WAIT
    while not status.exists():
        if time.monotonic() >= deadline:
            print(f"The setup has not ended yet. It goes on in Terminal on {mac['name']}; its output is in {log}", file=sys.stderr)
            return 75
        time.sleep(DESKTOP_POLL)
    print(log.read_text(errors="replace"), end="")
    code = status.read_text().strip()
    return int(code) if code.isdecimal() else 1
