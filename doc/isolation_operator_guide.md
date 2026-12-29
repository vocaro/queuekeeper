# Isolation operator guide

These procedures are for the operator of a Mac that hosts isolated work: installing Tart, preparing
and qualifying its guest baselines, qualifying a guest desktop, and the pilot on dedicated Macs.
Every approval they ask for still applies. The user guide says
[where each isolation decision is made](user_guide.md#where-each-isolation-decision-is-made),
including what a project configures. Start there if you only want to run an isolated lane.

This guide gives instructions, not results. What has been measured is recorded in the
[qualification matrix](isolation_qualification.md), and nothing here shows that a combination is
qualified.

- [Setting up Tart on a VM host](#setting-up-tart-on-a-vm-host)
- [Preparing and qualifying a Tart baseline](#preparing-and-qualifying-a-tart-baseline)
- [Qualifying a guest desktop](#qualifying-a-guest-desktop), including the
  [investigation of the blocked application starting conditions](#investigate-the-blocked-application-starting-conditions)
- [Qualifying isolated gates on dedicated Macs](#qualifying-isolated-gates-on-dedicated-macs)

## Setting up Tart on a VM host

Only a Mac whose operator wants to host Tart needs this setup. Run it outside a project
lane or admission. The `--host` selects the physical Mac, and the path and checks below
refer to that Mac's Queuekeeper login, including when it is a secondary Mac. The profile
names the intended VM profile. This command prepares only the Tart tool; a VM baseline
is a separate setup step when neither `--from-template` nor `--from-ipsw` is given.

```sh
qk farm vm setup books-ui-v1 --host worker --plan
```

Queuekeeper looks for a compatible existing Tart first. It searches the login's
`Applications`, `.local/bin` and `bin` folders, `/Applications`, and the standard
Homebrew installation folders under `/opt/homebrew` and `/usr/local`. A manual install
is supported, including the [upstream release archive](https://tart.run/quick-start/).
Keep `tart.app` intact and use its `Contents/MacOS/tart` executable. The Mac must have
Apple Silicon, virtualization support and macOS 13 or later. Discovery reads the CLI's
version and help, and reports the executable path, SHA-256, origin, commands and run
options. It does not start or enumerate guests.

To point Queuekeeper at a different existing installation, create `tart-settings.json`
beside `mac-settings.json` on the receiving Mac, normally in
`~/Library/Application Support/queuekeeper/`, for example:

```json
{"executable": "/Applications/tart.app/Contents/MacOS/tart", "allowInstall": false}
```

Use an absolute executable path. The configured path takes precedence and is the only
copy considered when it is set. `allowInstall: false` permanently declines Queuekeeper
archive installation until the operator changes the setting. `enabled: false` disables
Tart setup and discovery. No project configuration can set these policies. If discovery
reports a missing or incompatible copy, install or update one yourself and run the plan
again. Queuekeeper never replaces, updates or removes an external Tart installation.

For an optional Queuekeeper-owned installation, explicitly request the direct archive:

```sh
qk farm vm setup books-ui-v1 --host worker --install-tart --plan
qk farm vm setup books-ui-v1 --host worker --install-tart --apply PLAN_ID
```

Copy `planId` from the first command's JSON into the second command. Review the action,
release, expected SHA-256, signing team and destination first. Both calls need the same
options. With a healthy existing copy the action is `use-existing` and no download is
made, even with `--install-tart`. Otherwise the only supported automatic release is
Tart 2.43.0. Queuekeeper verifies the archive against the independently published digest,
extracts ordinary files into a private staging directory, checks the whole bundle's
Developer ID signature and Gatekeeper assessment, and validates the embedded CLI. It
requires no Homebrew or other package manager. A changed plan or failed verification
refuses activation, leaving any prior working copy selected. Repeat the plan after an
interruption; the host serializes installations. A manual, disabled or unavailable plan
is a diagnostic; applying it exits 2. A plan itself performs no download.

Setup changes no network or security settings. A VM has
[no network](user_guide.md#isolated-lanes-have-no-network), so it needs no packet filter such as Softnet.

Queuekeeper-owned software stays under `~/Library/Application Support/queuekeeper/tart/`
on the selected Mac. The `versions` directory contains its complete versioned bundles,
and `active.json` selects one generation. For removal, first stop all Tart setup and
VM work using that installation, including work on any profile sharing the Mac. Then
remove `active.json` and the Queuekeeper-owned generation directories under `versions`
on that Mac. Leave the setup lock file and operator settings in place, and do not remove
external copies or Tart's VM storage. Registration discovery, doctor and ordinary work
never install Tart. Installing the tool creates no guest or environment registration.

## Preparing and qualifying a Tart baseline

Guest setup is an operator action on the physical Mac that will host the guest. Install
or discover Tart separately. Guest qualification needs a compatible Tart with `exec`
and the advertised network and device-isolation switches, plus its guest agent in the
prepared template. It does not require macOS 27. On another Mac use a Queuekeeper
checkout that supports guest setup, or run the commands on that Mac with `--host here`.

Set the host's [environment resource budget](user_guide.md#resource-budgets-for-isolated-lanes)
first. Choose a VM count consistent with the Mac's resources and applicable macOS
licensing. The operator also approves a recipe in `tart-baselines/PROFILE.json`
beside `mac-settings.json` on that Mac. It contains no credentials. For example,
an operator using a prepared standalone VM with macOS 15.4 and Xcode 16.3 could use:

```json
{
  "contract": {"version": 1, "os": "macos-15.4", "toolchain": "xcode-16.3",
               "runnerProtocol": 1, "network": "none", "gui": false},
  "capacity": 1,
  "osBuild": "24E248",
  "xcodeBuild": "16E140",
  "xcodePath": "/Applications/Xcode.app",
  "runnerPath": "/usr/local/bin/qk-guest",
  "runnerSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "runnerVersion": "1.0",
  "accountState": "pre-consent",
  "guiGrants": [],
  "template": "cli-base",
  "ipsw": null
}
```

Replace the example builds, runner path and digest with those of the actual approved
guest tools. The runner must implement `baseline-probe`, a read-only command which
measures the guest's starting conditions. The response must be JSON with the pinned
`runnerVersion` and `runnerProtocol`, `accountState`, `guiGrants`, `gui`, and `network`,
along with `hostShares`, `personalAccounts`, and `reusableSigningKeys` all false, and
`testIdentity` true. It must check those conditions in the guest before responding.
The setup provider independently reads the OS version and build, the Xcode build and
the runner executable's digest before invoking that command. An absent or incompatible
runner leaves the registration pending. The runner contract also binds the absolute
developer tool and executable paths. The manual qualification path expects these guest tools to be installed. The packaged CLI runner has a separate staging path below.

Use a test-only login and leave Apple accounts signed out. A `pre-consent` recipe
requires an empty `guiGrants` list. A `signed-out` recipe with `gui: true` can specify
the approved `accessibility`, `screen-capture` and `automation` grants. Enter approvals
as needed inside the guest, and have the guest runner verify the grants for the actual
driver and identity. Signing in automatically does not grant privacy approvals.

For a prepared template, register it with the matching contract, then review and
apply qualification:

```sh
qk farm vm add cli-v1 --host worker --tart-template cli-base --os macos-15.4 --toolchain xcode-16.3
qk farm vm setup cli-v1 --host worker --from-template cli-base --plan
qk farm vm setup cli-v1 --host worker --from-template cli-base --apply PLAN_ID
```

The first command records a pending registration. The setup plan identifies the exact
source, host, recipe, Tart executable and required resources. It reads the stopped VM's
standalone disk, configuration and NVRAM to fingerprint its generation. A suspended,
linked, running or changed base is refused. The apply step takes exclusive host
admission for the qualification, clones the source to a generated name, boots only the
clone, checks the guest and verifies the clone has been removed before advertising a
ready registration. No host directories are shared. The guest's network
is disconnected, and a recipe whose network is not `none` stays `pending`. Guest audio, USB
accessories and clipboard sharing are disabled. The source is inspected again after
disposal. A second identical setup reports `ready` without another boot. Keep a
qualified base stopped and reserve its name for cloning. A job must verify the same
baseline identity before making its own disposable copy.

To create a new baseline from an Apple restore image, use a recipe with the approved OS
and build and `template: null`, and then run:

```sh
qk farm vm setup cli-v1 --host worker --from-ipsw latest --plan
qk farm vm setup cli-v1 --host worker --from-ipsw latest --apply PLAN_ID
```

Apple's Virtualization framework resolves `latest` to the supported URL and build in
the plan through a temporary, signed metadata reader. The receiving Mac needs working
Swift developer tools for this check. Applying a changed URL, version, build or recipe requires another review.
The approved local IPSW avoids selecting or downloading a different restore
image. Tart 2.43.0 uses its default shared network during IPSW restore according
to its [restore implementation](https://github.com/openai/tart/issues/1499).
Guest restore traffic has not been measured. The
disconnected link applies to the subsequent supervised first boot, runner staging,
qualification and workload clones. Do not treat IPSW restore as network-isolated.
For an operator-supplied local IPSW set `ipsw` in the recipe to an object with an
absolute `path` and independently checked `sha256`, and use `--from-ipsw approved`
in both commands. Queuekeeper checks compatibility and pins the digest, copies the
approved image into private staging and verifies that copy before Tart uses it.

Creation leaves a new QK-owned stopped candidate and reports `attended` with its
template name. A new profile is registered as pending. The plan detects whether the host and guest are both macOS 27 or newer
and the discovered Tart actually offers first-boot provisioning. Tart's password
option travels through arguments, so setup always leaves password entry to the
operator in the guest. Complete Setup Assistant, install the approved guest agent,
runner and pinned developer tools there, configure only the approved test identity
and permissions, and shut it down. Edit the recipe's `template` to the generated name,
then repeat the `--from-template` plan and apply steps. An imported original is never
booted or deleted by Queuekeeper. A QK-owned candidate's restore provenance is recorded
alongside the recipe under `tart-baselines/`.

Replacement waits for current leases to drain. A failed probe leaves the prior
generation registered and its files intact. Approve a different stopped template
name to replace it, and qualify that candidate first. If a create or cleanup is
interrupted and the host cannot establish the generated resource's absence, the
`baselineSetups` journal in `environments.json` retains its admission charge. The next
plan reports recovery is required. Keep the journal and `baseline-setups` indicator
intact. The operator can review a recovery plan and apply it, without restarting the Mac. The
setup's own process has to be gone. The plan's `stop` lists what it left running: the macOS service that
runs the VM, Tart or the first boot's window. Applying the plan ends exactly those processes, then checks
that nothing uses the VM. If any other program uses it, the plan names it and stops nothing. Restart the
Mac only if the recovery says that a process could not be stopped. The recorded resource must be provably
absent or still have its exact identity:

```sh
qk farm vm setup cli-v1 --host worker --recover-setup --plan
qk farm vm setup cli-v1 --host worker --recover-setup --apply PLAN_ID
```

Recovery uses the original setup's charge, removes only a confirmed stopped probe,
and preserves a stopped managed candidate with verified restore provenance. An
unfenced supervisor, missing concrete identity, changed or renamed resource needs
operator inspection. Never remove a template based on its name alone.

A VM whose setup failed is kept, and may be impossible to qualify. To start over, delete it, then restore
a new one:

```sh
qk farm vm setup cli-v1 --host worker --delete-candidate qk-base-NAME --plan
qk farm vm setup cli-v1 --host worker --delete-candidate qk-base-NAME --apply PLAN_ID
```

The plan lists the VM, its size, its staging folder, and its private record and password files. Applying it
deletes them, which cannot be undone. It refuses a VM that Queuekeeper did not make for this profile, that is
running or open in any program, or that a profile runs tests from. For a VM that was quarantined as evidence of an
interrupted setup, the plan says so, so note anything you still need from it first. Tart itself and other VMs stay. If the profile's recipe names the VM, set its `template` to null before restoring another.

Once a baseline is qualified, a lane that asks for its profile
[runs in a disposable copy](user_guide.md#running-a-command-line-lane-in-a-disposable-vm). Until then, such a lane
exits 78.

### Preparing the packaged command-line runner

Queuekeeper includes the standalone `qk-cli-8` executable's Swift source. Existing pinned `qk-cli-3`, `qk-cli-4`, `qk-cli-5`, `qk-cli-6` and `qk-cli-7` CLI baselines remain supported. It can
be built on the receiving Apple Silicon Mac using Xcode and installed through the
private Tart guest-agent channel. The command-line path requires no GUI
login service. The executable and preparation path
have synthetic verification. The currently supported native APIs establish scoped
facts, while guest-wide account, signing-key, privacy and console observations
remain unavailable. Strict verification therefore refuses qualification with the
packaged runner. The optional `fresh-provisioning` mode instead requires a locally
restored approved image, a supervised offline preparation history and scoped
observations on each fresh clone. Earlier `qk-cli-1` and `qk-cli-2` artifacts are
retired. Rebuild and approve the current artifact before preparing a candidate.

On the receiving Mac, from the Queuekeeper checkout, prepare a private artifact and
recipe for an empty profile. Substitute the actual approved macOS and Xcode builds.
The following example uses the stopped `cli-base` template from the earlier example.

```sh
umask 077
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -p "$settings/tart-baselines"
python3 scripts/qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_runner.py \
  "$settings/tart-baselines/qk-cli-8" --os macos-15.4 --os-build 24E248 \
  --toolchain xcode-16.3 --xcode-build 16E140 --template cli-base \
  > "$settings/tart-baselines/cli-v1.json"
```

The builder checks the native executable and its system library dependencies and
prints a recipe with its SHA-256, version and guest path. The artifact is kept next
to the private recipe on this Mac. Do not use an artifact or recipe supplied by a
project. Use the same command with `--existing` to print the recipe for an existing
artifact without rebuilding it. Use a separate private output file when reviewing
a replacement recipe. Keep the approved recipe accessible only to the operator.

Review and apply the managed copy plan on the selected parent. Substitute `here`
for `worker` when using the receiving Mac directly.

```sh
qk farm vm setup cli-v1 --host worker --prepare-template cli-base --plan
qk farm vm setup cli-v1 --host worker --prepare-template cli-base --apply PLAN_ID
```

For strict mode, the restore path can use `--from-ipsw latest` or
`--from-ipsw approved`. An imported original is never booted. The shipped
runner's fresh-provisioning mode requires the approved local IPSW restore path.
From an empty profile, build a private recipe using the actual approved IPSW
path, independently verified SHA-256 and OS/Xcode builds. If the executable
already exists, add `--existing` to generate the recipe without rebuilding it.

```sh
python3 scripts/qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_runner.py \
  "$settings/tart-baselines/qk-cli-8" --os macos-15.4 --os-build 24E248 \
  --toolchain xcode-16.3 --xcode-build 16E140 --mode fresh-provisioning \
  --ipsw /private/operator/approved.ipsw --ipsw-sha256 APPROVED_SHA256 \
  > "$settings/tart-baselines/cli-v1.json"
qk farm vm setup cli-v1 --host here --from-ipsw approved --plan
qk farm vm setup cli-v1 --host here --from-ipsw approved --apply PLAN_ID
```

Update only the private recipe's `template` to the reported stopped managed
candidate. Fresh-provisioning refuses imported template preparation and an
unreviewed or changed restore image. The CLI recipe explicitly records account and
GUI grant state as unknown. The operator must supervise each preparation boot
through Queuekeeper and use reviewed synthetic local accounts and materials.

#### Provisioning a macOS 27 command-line guest at first boot

An operator can opt a **new** disconnected fresh-provisioning CLI profile into
native first boot by adding `--first-boot provisioned` to the packaged runner
recipe command above. Use a new profile and a new approved IPSW restore, with
`--mode fresh-provisioning`. Keep existing templates and recipes as they are.
The project selects that profile in its lane and can set the existing `vmPolicy`
remote placement and maximum concurrent VM count independently. Only the
operator's host-local recipe can approve first-boot provisioning.

This option requires Apple Silicon, host and guest macOS 27 or newer, working
macOS 27 Swift developer tools, and the reviewed standalone Tart 2.43.0 layout.
Queuekeeper compiles and ad-hoc signs a fixed native reader and boot helper with
Apple's Virtualization entitlement. It uses the restored candidate's hardware
model, machine identifier, NVRAM and raw disk and holds Tart's own configuration
lock for the whole guest lifetime. It shares the reviewed bootstrap
materials read-only and one empty, private status folder that the guest can write,
with a disconnected link, no clipboard, no audio and no USB passthrough.
Queuekeeper reads only which of a few fixed file names appear in the status folder,
never what they contain, and removes it after the boot. The native first-boot API can provision the initial local
administrator only on the first boot after restore. New native setups automatically
log into that initial administrator account. The standard test login stays attended,
and SSH stays disabled. An attempted, changed or
previously booted candidate cannot be reused for automatic first boot.

The [macOS guest provisioning options](https://developer.apple.com/documentation/virtualization/vzmacguestprovisioningoptions)
provide the initial account and login preferences. They do not provide an
installer or launch-command hook. A guest-side login item or launch agent
requires prior installation and registration in the guest
([Service Management](https://developer.apple.com/documentation/servicemanagement/smappservice/register%28%29)),
so it does not bootstrap itself from a pristine restore. A Virtualization view
forwards input to the guest, but the framework does not expose the guest's
logged-in account or focused Finder item to that view. So the window opens the
reviewed Finder launcher with keystrokes typed blind into the guest, and repeats
them until the launcher answers through the status folder. The launcher and the
installer make their own identity checks however they were opened. macOS permission
prompts remain yours to answer. Keep SSH disabled and the guest disconnected for
this workflow.

Review the normal `--prepare-bootstrap CANDIDATE --plan` on the receiving Mac's
console using `--host here`, then apply its exact plan ID. The plan identifies
the native helper source, generated CLI installer and Finder launcher by SHA-256
alongside the three independently approved offline artifacts. Applying the reviewed plan starts the disconnected guest immediately. A
single row above the guest displays the `qk-admin` username and setup actions.
Click **Reveal Password** to view the setup credential when needed, and
**Hide Password** when done. It hides automatically after 15 seconds or when
the window loses focus, and can be revealed again until the guest shuts down.
The reveal stays open while you click into the guest to enter it manually.
New native setups use the disposable setup password `queuekeeper`. It is
valid only during attended setup. About a minute after the guest starts, the window
opens the reviewed launcher by itself, and the launcher gives `sudo` the setup password.
Leave the window in front and do not type in the guest meanwhile: the keystrokes stop
while another window has the focus. If the Mac says that it could not open the installer, open
**Install Queuekeeper CLI.command** from **My Shared Files → bootstrap** yourself.

The setup holds the whole Mac, so it waits at most 15 minutes for a person at each of these
points. The window shows what is needed, and the Mac says it aloud every three minutes:

- the guest's window is not in front, so the installer cannot be opened;
- the installer did not open after the window's last attempt;
- the opened launcher does not start the installer, as when `sudo` asks for a password;
- macOS asks for permission in the guest;
- the reopened installer asks whether to continue;
- the installer asks for the password of a `qk-test` account that you created;
- the installer stopped with a problem and nobody reopened it.

After that the guest shuts down, the Mac takes other work again, and the command's error says that
nobody answered and what was needed. That candidate is not used again; restore a new one. The whole
first boot also ends after 115 minutes.

The installer turns automatic login off inside the
guest and verifies the system status before proceeding. If it cannot verify Off,
use guest System Settings → Users & Groups → Automatically log in as → Off and
reopen the launcher. The installer also checks Off immediately before and after
password rotation. Vendor licensing and system permission prompts remain attended.
The installer replaces the setup password with a strong
unique random administrator password after all other installation steps,
verifies the new credential and rejection of the old one, then discards it.
A [desktop guest](#prepare-the-protected-desktop-service) instead keeps its administrator
password for you and signs in its own test account.
The guest must shut down normally. Queuekeeper requires protected rotation
evidence for the exact reviewed installer, restored generation and local account before staging,
qualifying or running a workload. The new automatic-login generation also requires
its protected disablement receipt and a fresh affirmative system status at each
of those boundaries. Existing manual-login generations retain their original
reviewed evidence requirements. If rotation starts but fails or is
interrupted, restore a new candidate. Earlier completed native setups retain
their reviewed random-password provenance. New strict-import qualification
reserves the native `qk-admin` account name for its managed fresh-provisioning
profile; an imported copy with that account cannot substitute for reviewed
native setup. Existing registered strict baselines keep their existing receipts.

The same toolbar offers **Type Password**, **Type Installer Command** and
**Paste** (the latter two are in **More** on a narrow window).
Select the intended guest password field or Terminal prompt first. Use the U.S.
or ABC keyboard layout in both the host and guest, with Caps Lock off and all
modifiers released. Queuekeeper checks the host layout, the focused guest view,
and the running VM during delivery. Virtualization does not identify the
currently selected field inside the guest or confirm its received text. These toolbar
actions send only printable ASCII keystrokes to this guest view, never Return.
For Type Password, wait for the completion status before pressing Return yourself.
Terminal password prompts normally show no typed characters. Return and keypad Enter
are suppressed while password keystrokes are being sent. If typing is interrupted or
refused, clear the field and select it again before reusing an action. The Xcode
extraction reports elapsed time periodically and its final exit status in guest Terminal.
**Paste** reads one explicitly requested plain-text host clipboard
snippet of at most 256 printable US keyboard characters, rejecting line breaks,
controls and other unsupported characters. It does not enable clipboard sharing.
**⌘V host text** is enabled by default for this attended window; turn it off using
the toolbar checkbox or the checked item in **More**.
Command-V then requests the same one-way typing operation from the focused
running guest after you release Command promptly. With the option off, Command-V retains
the guest's ordinary key handling and the explicit toolbar paste remains available.
The choice lasts for this attended setup window. Guest focus, modifier release
and character validation are required for every request. Clipboard sharing
remains disabled throughout setup and workload execution.

An operator can also approve an optional setup-only **Copy** companion. Ordinary
CLI provisioning needs no companion. On the receiving Mac, build the companion
from the current trusted toolkit under admission, in a private approved artifact
directory:

```sh
qk admit --here -- python3 plugins/mac-desktop/src/queuekeeper_mac_desktop/tart_guest_copy.py /private/approved/qk-guest-copy
```

Add the resulting JSON object as the value of `copy-companion` in the existing
private bootstrap manifest. It pins the executable and its reviewed source digest.
Review a fresh bootstrap plan; it includes the companion, source provenance and
**Enable Queuekeeper Copy.command** launcher. No separate guest installation, root
privilege or persistent service is required. The regular installer works without
this artifact and without using Copy.

During attended setup, open **My Shared Files → bootstrap → Enable Queuekeeper
Copy.command** in guest Finder as `qk-admin`, leaving that guest window open.
Select text in the guest, click **Copy** in Queuekeeper's host toolbar, then follow
the status prompt to press **⌘C in the guest**. Only a subsequent fresh single-item
plain-text clipboard change can be returned, within a short bounded request over
the original VM's isolated socket. The host checks guest focus and identity before
accepting up to 4096 UTF-8 bytes, rejects the current setup credential on both sides of the socket and does
not read the host clipboard. A different or stale change, unsupported payload,
connection failure or lost focus refuses the request. Copy can be repeated using
a new explicit gesture. The companion has no clipboard access until armed and
cannot prove which guest application supplied the fresh text. It exits with guest
shutdown and is never installed in a test clone. Actual guest transport requires
live qualification; if unavailable, continue with the ordinary offline installer.

Queuekeeper does not place this setup password in command arguments, environment,
logs, receipts, history, files or the clipboard. Automatic login and Remote
Login are disabled. Any Apple prompt still requiring approval belongs to the
operator. Do not sign into a personal account or connect the guest to a network.

At the **guest** administrator desktop, in Finder open **My Shared Files**,
then **bootstrap**, and double-click **Install Queuekeeper CLI.command**.
The read-only launcher verifies the guest administrator identity and reviewed
installer hash before Terminal invokes guest `sudo`. Enter the temporary guest
password. The plan is refused until you have
[accepted the Xcode license](#accepting-the-xcode-license-once). If Finder or macOS refuses to
open the launcher, use the normal guest Terminal procedure or the toolbar's
**Type Installer Command** action. In guest Terminal, the command is:

```sh
sudo /bin/bash "/Volumes/My Shared Files/bootstrap/install-cli.sh"
```

The pinned installer checks the dedicated virtual guest identity and all
artifact hashes, installs the vendor-signed Python package and expands the
Apple-signed Xcode archive, then applies the license you accepted for that exact
archive.
It runs Xcode first launch, creates the separate standard `qk-test` account
using the documented interactive password prompt with a generated secret,
installs the reviewed RPC-only guest agent and daemon, and shuts down the guest
on success. If macOS requests guest
administration approval, review it personally. The guest shuts down after 15 minutes
without that answer. The installer reports a prompt, timeout, authentication
or command failure without relaying the password dialogue.

New reviewed installers create private root-owned continuity checkpoints in the
same disposable guest. If licensing or first launch was interrupted, double-click
**Install Queuekeeper CLI.command** again. The installer verifies the completed
Python installation and Xcode's Apple code signature, then offers to retry
licensing and first launch without repeating the archive extraction.
After first launch is independently confirmed, the next checkpoint records a
completed toolchain. Reopening the launcher validates the applicable checkpoint
before offering recovery. Select `1` and Return to continue, or `2` and Return
to cancel. Completed licensing, extraction and Python installation are skipped
after that checkpoint.

If creating the standard account was interrupted, reopen the launcher. The installer
continues without a question: it creates the account if it is absent, or, if macOS had
only partly created it, checks that it is the expected local standard account and sets its
generated password. It does this only for an account that it recorded starting itself.

Otherwise, if no standard account exists, choose whether to retry secure creation or cancel
and create a separate **Standard** `qk-test` in guest **Users & Groups** with a
known test-only password. If a `qk-test` exists that the installer did not start, review that
Standard account there and reset its guest-only password if necessary. Reopen the
same launcher and choose to continue with the standard account; the installer
checks its local UID, groups, identity and home and authenticates as that standard
account before installing the RPC agent. A missing home is created only for the
positively identified account. If macOS asks whether Terminal may administer users,
review that guest-only permission prompt yourself; the automation never grants
consent. A changed account,
conflicting RPC artifact, missing or mismatched checkpoint refuses. An interrupted
installer interrupted before the completed archive-install checkpoint cannot prove
its toolchain materials were installed; inspect it or restore a new candidate. A completed checkpoint asks the operator to
shut down normally. For Terminal users the same explicit options are `--resume` and
`--resume-standard-account`. No shell command is required when using the launcher.
Do not widen permissions, connect the guest, or use a checkpoint from another setup.
The host waits for confirmed shutdown and removes its private staging share.
The later `--prepare-runner` and `--from-template` qualification independently
check the actual installed builds, standard identity, agent, runner, guest
mounts and disconnected network before admitting work. A stopped first boot
alone establishes no workload or guest-wide starting-state verdict.

The manual option below remains available for earlier macOS, strict profiles and
operators who prefer to create the accounts and prepare the guest themselves.

#### Accepting the Xcode license once

Before the first VM of an Xcode release, run this yourself in a terminal on any Mac of the farm:

```sh
qk farm vm license PROFILE --host NAME
```

It names the Xcode build and archive digest of the profile's bootstrap manifest and links the
license. Type `agree` to accept it. The receiving Mac records the archive's digest, and from then on
the guest installer accepts the license for you in every VM made there from that archive. A new Xcode
archive has another digest and needs its own acceptance. A plan for a native first boot is refused until
then, so that no guest holds the Mac while it asks; make a new plan after accepting. An agent must not answer this for you, and the command refuses
without a terminal.

#### Starting an attended step from another Mac

Applying `--prepare-bootstrap` or `--prepare-runner` with `--host NAME` opens the step in Terminal on
that Mac's own desktop, waits for it and prints its output. The Mac must be logged in to the farm
account with its screen unlocked. The step takes its turn like other work, so the guest's window can
open later than Terminal's. Do the steps inside the guest there, or over Screen Sharing. If the
connection ends, the step goes on; its output stays in that Terminal window. Look there before you
start it again. With nobody logged in, a runner stage that needs no desktop runs as before, and any
other refuses.

#### Attended offline bootstrap without a guest agent

If the candidate lacks a working guest agent or tools, prepare the agent executable
from an independently reviewed Tart Guest Agent release and, as needed, an approved
local Python 3.14+ installer package and Apple Xcode archive. Obtain these outside
Queuekeeper, using their respective vendor instructions. Review the artifact contents
and independently confirm their digests. Queuekeeper never downloads these artifacts.
Place the manifest in `tart-baselines/cli-v1-bootstrap.json` beside the mode-0600
recipe on the receiving Mac. Set mode 0600 and substitute actual paths and SHA-256
values. Python and Xcode may be omitted for strict imported candidates when already installed. Fresh-provisioning requires all three reviewed local artifacts.

```json
{
  "agent": {"path": "/private/operator/tart-guest-agent", "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
  "python": {"path": "/private/operator/python.pkg", "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
  "xcode": {"path": "/private/operator/Xcode.xip", "sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"}
}
```

Review the plan from either Mac. Apply it on the receiving Mac's desktop,
with `--host here` and a plan reviewed on that Mac, or
[start it from another Mac](#starting-an-attended-step-from-another-mac):

```sh
qk farm vm setup cli-v1 --host here --prepare-bootstrap CANDIDATE --plan
qk farm vm setup cli-v1 --host here --prepare-bootstrap CANDIDATE --apply PLAN_ID
```

The receiving Mac copies only the reviewed bytes into a private temporary directory
and exposes that directory read-only during this explicitly attended boot. It opens
the Tart guest window with a disconnected link and clipboard, USB and audio
integrations disabled. Tart documents the read-only directory mount at
`/Volumes/My Shared Files/bootstrap` on macOS 13 or newer on both host and guest.
An earlier compatible guest can use attended manual preparation with a separately
qualified runner. **This boot can hold the whole Mac for up to an hour:** nothing else starts
there until you shut the guest down, and nobody is reminded. After an hour Queuekeeper stops the
guest, and that candidate must be restored anew, so have everything ready before you start. The plan and the command's output say so too. The setup journal charges the receiving Mac
until the guest is stopped and the staging directory removed. No guest workload
or qualification runs during this boot.

Inside the candidate, complete Setup Assistant with a dedicated synthetic local
administrator, leave Apple Account and Internet Accounts signed out, and create
a separate standard `qk-test` account with home `/Users/qk-test`. Use only guest-local
credentials entered interactively. Apple documents the first local user as an
administrator and standard users as administrator-created accounts. Review the
[account setup instructions](https://support.apple.com/en-ie/guide/mac-help/mchl3e281fc9/27/mac/27).

In the guest's administrator Terminal, check the copied artifact hashes against the
reviewed plan. Install the reviewed agent and the generated RPC-only launch daemon,
which has the fixed `UserName` of `qk-test` and omits clipboard and disk-resize
options. If the imported candidate already has a different active Tart guest agent,
resolve its vendor-documented service configuration before installing this one.

```sh
media="/Volumes/My Shared Files/bootstrap"
/usr/bin/shasum -a 256 "$media"/*
sudo /usr/bin/install -d -o root -g wheel -m 0755 "/Library/Application Support/Queuekeeper"
sudo /usr/bin/install -o root -g wheel -m 0755 "$media/tart-guest-agent" "/Library/Application Support/Queuekeeper/tart-guest-agent"
sudo /usr/bin/install -o root -g wheel -m 0644 "$media/org.queuekeeper.tart-guest-rpc.plist" "/Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist"
sudo /bin/launchctl bootstrap system "/Library/LaunchDaemons/org.queuekeeper.tart-guest-rpc.plist"
```

The upstream [Tart guest agent](https://github.com/openai/tart-guest-agent/blob/main/README.md)
documents `--run-rpc` for network-independent `tart exec`. Apple's
[launchd property list reference](https://github.com/apple-oss-distributions/launchd/blob/main/man/launchd.plist.5)
documents the identity assigned by `UserName`. The exact standard-user daemon
behavior on each supported guest OS remains a pilot measurement.

If Python is needed, verify the package's vendor signature and install it inside
the guest, using the reviewed offline artifact.

```sh
/usr/sbin/pkgutil --check-signature "$media/python.pkg"
sudo /usr/sbin/installer -pkg "$media/python.pkg" -target /
```

If Xcode is needed and the approved destination is empty, expand the reviewed
Apple-signed XIP in a private guest directory and install the approved Xcode.
Substitute the recipe's actual Xcode path as needed.

```sh
mkdir -m 700 "$HOME/qk-xcode-stage"
cd "$HOME/qk-xcode-stage"
/usr/bin/xip --expand "$media/Xcode.xip"
test ! -e /Applications/Xcode.app && sudo /bin/mv Xcode.app /Applications/Xcode.app
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -version
sudo /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -license
sudo /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -runFirstLaunch
```

Complete the vendor prompts and licensing steps inside the guest; Queuekeeper
does not accept licenses or send credentials. Apple documents
`xcodebuild -runFirstLaunch` for installing required components. If the candidate
needs additional network access or approval to complete setup, stop and obtain a
separately approved provisioning process. Queuekeeper will never switch the
candidate to a connected network. See [Xcode's component installation instructions](https://developer.apple.com/documentation/xcode/downloading-and-installing-additional-xcode-components).

Shut down the candidate and close its Tart window. A normal stop removes the
read-only staging share and records the offered artifact identities as preparation
evidence. It does not claim the tools are installed. If an interrupted stop cannot
be verified, use `--recover-setup`; recovery retains the setup charge and the
private staging directory until the setup is proved to have ended, or the Mac has restarted,
and the concrete ownership is confirmed.

#### Verify the bootstrap and stage the runner

Review and apply the runner delivery plan on the selected parent:

```sh
qk farm vm setup cli-v1 --host worker --prepare-runner CANDIDATE --plan
qk farm vm setup cli-v1 --host worker --prepare-runner CANDIDATE --apply PLAN_ID
```

The parent takes exclusive admission and boots the owned candidate with a
disconnected link, no shared directories, and the guest integrations disabled.
It independently checks the actual standard login, approved OS and Xcode versions,
Xcode first-launch status, and Python 3.14 or newer. The guest probes prefer
installed Python in /usr/local/bin or /opt/homebrew/bin before the system shim;
CLI workload commands can use the selected installation. After an attended bootstrap it
also checks the installed agent and daemon digests. It sends the runner on the
guest-agent socket, checks the installed digest, system dependencies and code
signature, and reads the runner's scoped diagnostics. The diagnostics check the
runner's direct parent path for the reviewed RPC agent as well. The candidate is
stopped before the setup charge is released. An absent agent or missing prerequisite
produces an attended reason. A rejected scoped probe reports the validated
`refusalDiagnostics` facts when available, plus bounded filesystem-type/locality
or address-family counts in `refusalCategories` when a mount or address check
refuses. A visible-private-key refusal can also report presence categories for
the guest system, test login and other listed file keychains. It does not reveal
key material or identifiers, and no refusal category qualifies the candidate.
If the diagnostic cannot return validated categories, the result reports an
allowlisted phase code in `keychainDiagnosticFailure`; no raw guest output is included.
The compiler runs with a private home and cache; the diagnostic itself uses the
reviewed standard guest account home. Unavailable or unlisted is inconclusive. Review a fresh plan after resolving that step.
Reapplying the same installed runner is safe, and a different installed artifact
or ready baseline is protected from replacement.

Qualification remains a separate disposable probe, which must pass before the
candidate is registered as ready. Run the following from the sender or receiver:

```sh
qk farm vm setup cli-v1 --host worker --from-template CANDIDATE --plan
qk farm vm setup cli-v1 --host worker --from-template CANDIDATE --apply PLAN_ID
qk doctor --isolation --host worker --profile cli-v1 --probe
```

The packaged runner's `baseline-diagnostics` reports scoped observations.
Strict `baseline-probe` still requires all guest-wide typed facts and refuses
when any is unavailable. With an explicitly approved fresh-provisioning recipe,
qualification instead verifies the recorded restore, supervised offline boot,
installed tool/agent identities, staged runner, and exact stopped disk generation.
On its disposable probe and every workload clone it checks the runner's standard
local identity, RPC parent, local mounts and disconnected addresses independently.
For CLI profiles it refuses a reported visible key or primary console user. Inaccessible file
keychains or primary-console readings remain unknown, as do guest-wide account,
signing-key, privacy and complete console state. The receiving Mac checks the
mode and provenance identifier on every attempt. Unmeasured modifications to
the stopped candidate invalidate its preparation history. A `--prepare-runner`
stage that was interrupted, as by a crash, does not cost you the candidate: applying its reviewed
`--recover-setup` plan records that boot as an unapproved attempt, and you can plan `--prepare-runner`
again. Queuekeeper cannot tell whether the VM was also changed between the interruption and the
recovery, so restore a separate candidate if you or anyone else opened it. After an interrupted
first boot, or any other unverifiable one, always restore a separate candidate.
For a disconnected fresh-provisioning CLI profile only, the operator may
explicitly add `"systemKeychain": "allow-system-records"` to its private recipe
contract (or use `--system-keychain allow-system-records` when generating a recipe).
An unqualified, intact managed candidate can be staged again under that reviewed
policy without repeating its restore or attended setup. A verified profile
requires a separate candidate to change the policy. Each staged, qualified and
workload observation classifies all listed file keychains and checks the known
test-login keychain locations. System records are allowed under this policy.
Detected private keys outside System, unavailable classifications, and an
unattributed aggregate refusal prevent qualification. A category of `not-listed`
provides no evidence of absence. System presence provides no evidence of key
identity, origin, usability or safety. Guest-wide signing facts remain unknown.

A desktop profile needs no such policy. macOS puts private keys of its own in the System
keychain and, at the first sign-in, in `qk-test`'s login keychain. The protected service
therefore looks, from inside the signed-in session, for a signing identity: a private key
with its certificate. It refuses a guest that holds one, and one whose login keychain it
cannot read is not ready. A private key without a certificate, such as an imported SSH key,
is not detected.

The strict path remains available for independent runners that can prove the
original full contract. See [native CLI observation limits](developer_guide.md#native-cli-observation-limits).
What was measured on real VMs, and what was not, is in the [qualification record](isolation_qualification.md).

## Qualifying a guest desktop

Desktop execution is opt-in. An ordinary app profile, whose `desktop.mode` is `ui`, has run real tests:
on macOS 27.3 a test typed into TextEdit and read the text back, each time in a new disposable copy with
nobody clicking ([record](isolation_qualification.md#desktop-tests-in-a-disposable-vm)). The special
`books` and `picker` modes refuse every run. Queuekeeper supplies the
supervisor and optional protected [guest login service](developer_guide.md#guest-desktop-runner).
The Tart guest agent is a transport. It cannot establish an actual login guard.
The parent takes ordinary physical admission. Leave its foreground settings alone.

The packaged native runner's `desktop-diagnostics` command is available through the
approved guest-agent channel in a disposable guest. It reports whether it is in the
dedicated console session, whether the display is awake, and the scoped Accessibility
and screen-capture preflight results. It reports an unlocked screen only when
both console and registry lock readings explicitly agree. These are diagnostics
only. No permission is requested. The optional protected service separately
establishes the real console guard and exercises the requested scenario. Keep CLI-only recipes unchanged.

A fresh-provisioning desktop recipe still needs an approved local IPSW, the
offline preparation history and the exact stopped generation. It also needs
`gui: true`, the independent `desktop` recipe below and the requested scenario's
account state and grants. A fresh-provisioning desktop lane must explicitly request
the matching mode. The parent qualifies the desktop with the same guarded scenario
and launcher as strict mode, and refuses a registration carrying only CLI evidence.
The scoped console observation never proves guest-wide account, key or privacy state.


### Prepare the protected desktop service

The current packaged desktop runner uses the same pinned qk-cli-8 executable
for the Tart relay and hardened console helper. The optional root broker runs
only inside the disposable guest. Its signing key is a randomly generated
request authentication secret, separate from the executable's ad-hoc code
signature. Keep it in the receiving Mac's private recipe and the root-owned
guest config. Do not pass it to a project, the guest workload or a command-line
argument. Replies and workload frames are authenticated as well.

Build the approved runner first as described above. Before restoring the
candidate, prepare a private service payload using the actual approved guest
Python executable path and SHA-256 from the reviewed Python runtime, and the
approved Tart agent SHA-256. Use the guest's canonical root-owned Python
executable path, not a user-managed shim. The tool builds local artifacts only.
For a picker recipe, build and approve the qk-picker-2 artifact below first,
then include `pickerArtifact` in the recipe before building this payload.
The payload pins the complete root-owned picker bundle as well as the runner.

For a newly restored, disconnected `fresh-provisioning` GUI profile on the
supported macOS 27 setup path, the operator can explicitly add
`"firstBoot": "provisioned-desktop"` to the private desktop recipe before
reviewing its restore. This is the desktop form of the [native first-boot
workflow](#provisioning-a-macos-27-command-line-guest-at-first-boot). It requires
the approved protected `desktopService` and complete offline agent, Python and
Xcode materials. The existing CLI option `firstBoot: provisioned` remains
reserved for CLI recipes, and the desktop option cannot use the CLI System
keychain exception. Use a fresh managed candidate, never a previously booted one.
The reviewed guest installer removes group/other write access from everything in
the interpreter's version of the Python framework, because the approved package
installs most of it writable and the protected service refuses such a runtime. It checks the
canonical path, root ownership, and exact interpreter digest first, then verifies
the strict interpreter and protected service requirements. Unexpected owners,
special files or materials still refuse setup. The repair takes place
inside the already privileged disposable guest installer. The installer then waits for
the service to answer, and refuses with the service's own reason if it does not start.

```sh
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -m 700 "$settings/tart-desktop-service"
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_desktop_service \
  "$settings/tart-desktop-service" "$settings/tart-baselines/PROFILE.json" \
  "$settings/tart-baselines/qk-cli-8" --python GUEST_PYTHON \
  --python-sha256 PYTHON_SHA256 --agent-sha256 AGENT_SHA256
```

Merge the complete private `desktop-service-approval.json` object into the
profile recipe as `desktopService`. The build prints only the nonsecret
artifact digests. Add two reviewed files to the host's existing
`PROFILE-bootstrap.json` manifest. The keys are `desktop-service` for
`desktop-service.json` and `desktop-installer` for `install-desktop.py`, each with
the same absolute `path` and `sha256` fields as the offline bootstrap artifacts.
Use the receiving Mac's normal `--prepare-bootstrap` plan and apply procedure.
The plan refuses missing or changed artifacts and the registered preparation
history binds the pair along with the approved Tart agent and other tools.

For `provisioned-desktop`, apply the reviewed bootstrap plan on the receiver's
desktop, there or [from another Mac](#starting-an-attended-step-from-another-mac). The same native guest window provisions the synthetic local
administrator and opens **Install Queuekeeper CLI.command** from the guest's
read-only bootstrap share. Its desktop variant pins both service files in
addition to the tools and installs the protected broker with the approved
Python executable after authenticating the standard account. Queuekeeper
generates the `qk-test` password and the replacement `qk-admin` password for each candidate,
so there is none to choose. Each has eight letters, which is enough for a guest with no network;
for a longer one, write up to four groups such as `abcd-efgh-jkmn-pqrs` to the files named below,
with mode 0600, before the first boot. It passes them to the installer in private files in the bootstrap
share, which is removed after the boot, and keeps copies for you in
`tart-baselines/CANDIDATE.desktop-password` and `tart-baselines/CANDIDATE.admin-password`
in the receiving Mac's Queuekeeper settings folder, readable only by your account. No
plan, receipt or log holds them. You need the administrator's to grant the guest its privacy
permissions; anyone who can read your account's files can administer that guest with it.
The installer turns automatic login off for the administrator and on for `qk-test`, because
each disposable clone starts with nobody at its login window. Queuekeeper refuses a desktop
guest that signs in any other account. Review any guest system
administration prompts yourself. No
privacy permission is granted by the installer. The administrator's temporary
setup password is rotated by the same verified mechanism used by CLI first
boot, and the guest shuts down. An uncertain or interrupted installation
refuses; restore a new candidate if the service was partially installed.

The subsequent `--prepare-runner` apply for an explicitly provisioned desktop
profile also uses the receiver's desktop, and can be
[started from another Mac](#starting-an-attended-step-from-another-mac). It starts the guest
with a visible window, the isolated data link and no host clipboard, audio,
USB or shared folders. The guest signs in `qk-test` by itself. If it shows its login window
instead, use the password that the command shows in its Terminal window just before the
guest starts, which also shows the administrator's.
At its first sign-in, macOS shows `qk-test` its Setup Assistant, which covers everything else: click
through it, without an Apple Account. The guest then opens the target app and shows macOS's own
questions. Answer them yourself, with the `qk-admin` password each time System Settings asks for
one; Queuekeeper grants nothing. On macOS 27 there are three:

1. **Automation**: allow Python to control the test app.
2. **Screen & System Audio Recording**, under **Privacy & Security** in System Settings: turn on
   `python3.15`, or the version that the guest has.
3. **Accessibility**, which macOS 27 keeps for Python under **System & App Protection Override** in
   **Privacy & Security**, not in the Accessibility list. If Python is not listed there, click **+**, press
   Command-Shift-G, enter the interpreter's path, such as
   `/Library/Frameworks/Python.framework/Versions/3.15/bin/python3.15`, and open it. Click
   **Override System Protections**, confirm each item, and click **Allow System & App Protection Override**.

Once those are allowed, the guest makes a short recording, and macOS says that Python is requesting to bypass
the system private window picker. **Nobody has to answer that.** macOS 27.3 asks it once, so the step leaves the
question open and shuts the VM down; after the next start the guest records without being asked.

![macOS asking which apps Python may control](../assets/tart-protection-override-apps.png)

![macOS's warning before it allows the override](../assets/tart-protection-override-warning.png)

![macOS asking to bypass the window picker](../assets/tart-window-picker.png)

What was tried for that question, so that nobody has to try it again (macOS 27.3, in disposable copies of a VM):

- Left unanswered, with no window through which anyone could have answered: after a restart the guest recorded
  without a question, and the whole desktop check passed. This is what Queuekeeper relies on.
- Recording for the first time in a disposable clone does not work: the question is still open there, and
  covers the app that is tested. So the VM itself has to have been asked before it is cloned.
- Writing the approval into the guest is not needed and not supported. macOS keeps it in the
  `group.com.apple.replayd` folder, which the guest's Python cannot read even with its three permissions.
- Apple's setting that turns the question off, `forceBypassScreenCaptureAlert`, only counts when a device
  management service (MDM) installs it, which a disconnected VM does not have.
- Having the guest press **Allow** itself was considered and not needed.

On an ordinary Mac each approval has a date, at first 30 days on, after which macOS may ask again. That has not been
seen in a VM yet. If qualification or a test reports that it still waited for a macOS notification or question, run
`--prepare-runner` again.

The three permissions above cannot be given in advance either. System Integrity Protection guards the database
that holds them, and the supported way around it, a privacy profile, again needs MDM. They stay in the VM through
restarts, clones and [updates of its service](#prepare-the-protected-desktop-service).

The command prints what the guest still needs each time that changes, and the receiving Mac
says it aloud while it waits. For Books, open the system Books app within that synthetic login if
requested for the read-only diagnostic. Queuekeeper waits up to 15
minutes, then reports what is left as `desktopMissing`. If the protected service has not
answered within three minutes, it stops, because signing in cannot change that. It reports
`desktopStartingConditions` and sanitized
`desktopDiagnostics` even if fresh-provisioning subsequently refuses. This
attended staging is an experiment; it never approves a profile or changes the
independent qualification and native workload guards. A qualified CLI profile
and ordinary headless GUI probe retain their previous behavior.

For the manual path, during the explicitly attended, disconnected **guest**
bootstrap, after the approved standard test account, root-owned Tart agent and Python are installed,
verify the payload and installer hashes against the reviewed plan from the
read-only bootstrap share. Inside the disposable guest, invoke the installer
with its reviewed payload SHA-256. The following example uses the actual
approved guest Python and the mount's actual path.

```sh
sudo GUEST_PYTHON -I -S BOOTSTRAP_MOUNT/install-desktop.py \
  install BOOTSTRAP_MOUNT/desktop-service.json PAYLOAD_SHA256
```

The installer creates the fixed root-owned broker, hardened native helper,
trusted Python bootstrap, private configuration and system launch daemon. `install`
will not replace an existing service. It never changes the dedicated user's
permissions or privacy settings. Shut down the candidate and follow the
existing `--prepare-runner` and disposable qualification workflow. The receiving
Mac checks a challenged, authenticated service status when staging, qualifying
and before every attempt. A service status identifies the installed broker and
artifacts; it does not establish actual console readiness or a qualified lane.

When a new Queuekeeper version changes the service or its runner, replace them in the VM that a
`provisioned-desktop` profile already has. The VM keeps its account and the permissions you allowed. On the
receiving Mac, from a checkout of the new version:

```sh
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_desktop_service update PROFILE
```

This builds the runner if it is missing and a new service payload with a new key, and approves both
in `PROFILE.json` and `PROFILE-bootstrap.json`. The recipe keeps the approval that it replaces as
`previousService`; leave it there. The VM has not changed yet, but the profile runs no tests from here on.
Then review and apply `--prepare-runner` as for the first setup. Its plan names the service that it replaces
as `replacesService`. In the VM, the new installer runs as `qk-admin` with the password recorded for the
candidate, and replaces only a service whose files match the recorded payload exactly and that no test
holds. The step then waits only for permissions that are still missing. The replacement is recorded in the
VM's private history, and a profile that was ready has to qualify again. If the step fails, review and
apply it again: it finishes a replacement that was interrupted between removing and installing.
A VM whose `qk-admin` password was not recorded, or that was set up by hand, needs a separate candidate instead.

**Checking that a test can use the VM.** Once a TextEdit (`ui`) profile is ready, whether new or updated, run
`qk run desktop-vm-smoke` in Queuekeeper's own checkout. In a disposable copy of the VM it types a sentence into
TextEdit with real key presses, corrects it, and reads the text back from the window. It also checks that the
copy holds nothing of an earlier run. The lane names the profile `ui-586-clean`; for another profile, change its
`isolation` in `queuekeeper.json`. It is never part of the gate. Exit 0 means that it passed, 1 that a check
failed, and 3 that the VM gave no verdict, so run it again. `scripts/desktop-vm-smoke` is also an example of a
desktop test that needs nothing but Python, and refuses to type on a Mac that is no VM.

To remove from a disposable candidate, use the original
reviewed installer and payload with `remove` in place of `install`. The installer
fences an in-flight request, refuses unresolved leases, verifies the exact
installed files and confirms the launch daemon has stopped before removing its
own files. If the journal is unresolved or the artifact identity has changed,
retain the evidence and use the managed candidate recovery or disposal path.
Never invoke either command on the parent Mac.

For the authorized `ui` pilot, each disposable clone signs in `qk-test`, and Queuekeeper opens the
target app and brings it to the front before a test, waiting up to two minutes. If it cannot, the
refusal says what the guest's screen still waited for. The app must show exactly one window.
Do Not Disturb is not needed: the guest has no network and no personal account, and a notification
or system question seen anywhere on its screen ends the test without a verdict, so that the test
has to be run again. The screen is checked several times a second, so a shorter flash can be missed.
The helper monitors target activation, login, sleep, screen lock, display
reconfiguration and window visibility, creates and verifies its display
assertion, sends an actual non-interacting Automation query, checks the
Accessibility window and verifies advancing ScreenCaptureKit frames from the
visible display throughout the guarded lease. A blank or stalled interval, an
unavailable permission, or a visible system prompt causes refusal even if a
later frame or focus check succeeds. It restores original voice and focus when independently safe
and releases only its own display assertion. Any prompt or guard loss gives no verdict.

**What a `ui` test can do beside its app.** The app in the profile must stay in front, and VoiceOver must stay as it
was when the test began. A test may open another app in the background (`open -g`) and read its windows through
Accessibility, and must quit every app it opened, or the run gives no verdict. Tried on macOS 27.3 with a TextEdit
profile:

- `open -g -a Books FILE.epub` raised no permission question, and the test could read Books' window. Books then showed
  its "Welcome to Apple Books" screen, which waits for its Get Started button. Nothing pressed it, so whether the
  book was imported is unknown.
- Starting VoiceOver ended the session without a verdict. A `ui` test cannot use VoiceOver.

A test in which Books itself is in front needs a profile made for Books, which macOS asks a person to approve once in
the VM. That was not tried.

Books and pre-consent picker profiles currently refuse before native mutation.
The protected Books diagnostic may show a scoped sign-in or sign-out menu
indicator and a readable VoiceOver publication. The entire library and both
sync settings remain unknown. VoiceOver's last phrase alone cannot establish
that the intended book just spoke. The picker has no documented preflight for
undetermined Documents consent, and the grant-free baseline cannot use the
authorized Accessibility notification observer. A completed picker exchange
with synthetic console facts cannot qualify that baseline. The specific
[guest desktop runner limitations](developer_guide.md#guest-desktop-runner)
need resolution before these profiles can be enabled.


### Investigate the blocked application starting conditions

This optional experiment needs separate approval from the Mac's owner. Do not run it on
this Mac or on a baseline containing an existing account or user library. It
is an investigation of evidence required by the current contract; it does not
qualify either profile.

Prepare two independent stopped candidates per scenario using the same approved
image, offline materials and dedicated fresh standard login. For the clean arm,
create the login inside the disposable guest with an independently witnessed,
recorded account creation and first-login boundary, with no sign-in, migration,
restored user files or other application use. Do not reuse a template that
already contains that login. Keep a separate administrator, and record the
approved artifact and account incarnation in the private experiment record.
For the comparison arm, use equally synthetic inputs but intentionally perform
a prior local Books import or prior picker launch, respectively, before the
attended boot ends. For a copied-state comparison, prepare an independent
synthetic login and deliberately copy only synthetic prior state using approved
system mechanisms. Do not change privacy grants or probe protected Documents
content.

For each arm, stop and fingerprint the candidate, and run the normal reviewed
`--prepare-runner` procedure. Its structured result includes
`desktopStartingConditions` for the current protected payload. Check
`brokerLease`, `loginContinuity` and the scenario-specific unknown facts. Both
arms can have valid fresh-provisioning evidence and report a matching login and
no broker lease. A changed home or account identity is refused. Replay a status
only in synthetic tests; a new challenge is required for every real observation.
An interrupted preparation or a changed stopped-generation digest cannot qualify.

For Books, first assess whether the OS exposes the complete signed-out, empty
library and separate sync settings independently, without opening unrelated data.
Record the Books Account-menu indicator, System Settings iCloud Books option,
Books General sync settings, and what the visible Library view covers. Apple
[documents separate synchronization settings](https://support.apple.com/guide/icloud/mm3941ae3362/icloud)
and [hidden purchases](https://support.apple.com/guide/books/ibksa4e88313/mac).
The runner cannot certify completeness from these views today. If an independent
supported observer becomes available, compare a new unique synthetic EPUB with
the known prior import, and establish the visible book, actual new VoiceOver
publication and restored state. Without that observer, an offline isolated
synthetic book experiment could describe a specific book interaction only; it
could not certify the original whole-library contract. Do not import under the
current protected Books profile while its starting state remains unknown.

For the picker, independently establish the first launch of a previously unused
pinned app identity in the synthetic login and record whether the responsible
process and panel can be observed without permissions. Apple's
[privacy rules](https://support.apple.com/guide/security/secddd1d86a6/web) and
[Open panel documentation](https://developer.apple.com/documentation/appkit/nsopenpanel)
describe distinct consent and user-selected-file access. The panel can report
its own cancel and selection completions, even when the OS consent value is
unknown. Examine whether a supported observer can establish untouched Documents
consent and notification suppression without granting Accessibility, and confirm
actual panel ownership. Never use TCC database changes or a direct protected
file-access probe. A first broker-controlled panel test alone would say only what
happened during that interaction. It cannot qualify the original pre-consent
scenario. Until all independent facts are available, leave the protected picker
disabled; the existing one-shot synthetic harness can be considered for a distinct
attended comparison only within the separately approved experiment.

Record the measured and unknown facts separately, with sanitized evidence and
confirmed clone disposal after each independent test. Bring the results back to
#586 before proposing any alternate assurance or qualification behavior.

### Compare a guest desktop with a physical Mac

This comparison is optional. It needs none of the experiment above and does not share its approval: ask the
owner for the test Mac and a time window.

Use disposable test equipment and a dedicated standard login with a synthetic home.
First qualify a disconnected command lane. Then repeat the following checks on a
dedicated physical test Mac and in a fresh disposable clone with the same OS build,
app, runner and display geometry. Record the builds, capture results, timings, failures
and limitations under a comparison ID. Keep raw captures on test equipment and publish
only sanitized results.

1. Prove the console login is active and unlocked. Verify advancing frames at the
   requested dimensions with the parent window hidden. For authorized runs exercise
   Automation and Accessibility against the exact process and compare visible window
   captures from the pinned runner. Check that an intervening notification, focus
   change, sleep or lost lease stops input. Confirm the parent keeps its own focus.
2. In Books check the account and library in the app. Require signed out, sync off
   and zero items before importing the unique synthetic EPUB. Compare the visible page
   and VoiceOver's published phrase “The silver moon rises over the quiet lake” on both
   systems. Interrupt a repeat. Verify VoiceOver, notifications and focus return to
   their original states, only the fixture is removed and the clone disappears.
   Deleting a book cannot undo sync. Refuse an unknown account or library.
3. Use a different, untouched pre-consent baseline for the instrumented picker app.
   Check the responsible app and launch context. Cancel synthetic Documents with zero
   imports and select only the single verified scratch EPUB in the positive case.
   Leave Documents, Accessibility, Automation and screen recording unapproved.
4. Keep hardware timing, physical audio output, display hardware and device checks
   native. Never infer these capabilities from speech text or a virtual display.
   Leave any unsupported combination disabled.

### Build the instrumented picker app

The optional instrumented picker app can be built for review without installing
or invoking it. From the toolkit checkout, create a private artifact directory and
run:

```sh
settings="$HOME/Library/Application Support/queuekeeper"
mkdir -m 700 "$settings/tart-picker"
qk admit --here -- env PYTHONPATH=plugins/mac-desktop/src:src/python \
  python3 -m queuekeeper_mac_desktop.tart_picker "$settings/tart-picker/qk-picker.app"
```

The build prints the signed bundle's digest manifest. Keep the reviewed artifact
and manifest in the operator's private settings. In the separate private picker
baseline recipe, set `desktop.bundle` to `org.queuekeeper.guest-picker` and add
`pickerArtifact` containing the absolute app `path` and the complete printed
`manifest` object. The existing `--prepare-runner` plan checks this signed artifact
and requires explicit apply for delivery into the managed, disconnected candidate
at `/Users/qk-test/.qk-picker/qk-picker.app`. The receiver rechecks the installed
manifest, code signature and dependencies during qualification and every attempt.
An interrupted incomplete bundle refuses a repeat; prepare a new owned candidate.
For the protected service, the payload also delivers a root-owned, reviewed
copy of the qk-picker-2 app. The broker's pipe binds each interactive command
to the attempt, lease, fixture and challenge. The app observes its actual
panel completion and rechecks the synthetic file. A remote panel that refuses
app-local selection gives a bounded refusal. The previous one-shot harness
remains available for attended comparison. The native guard must independently
establish untouched Documents consent and notification suppression before the
broker starts the picker. These observations are currently unavailable without
the forbidden privacy changes or grants, so the packaged native picker refuses
reservation. Record the unsupported result in the physical comparison rather
than installing a permissive helper.

### Approve and qualify a desktop recipe

Set `gui` to true and `network` to `none` in the
[baseline recipe](#preparing-and-qualifying-a-tart-baseline). Add a `desktop` object
with the display's size, the test login's `uid` and, in `comparison`, a label under which you keep your record. For
example,

```json
{"mode": "ui", "bundle": "com.apple.TextEdit", "uid": 502,
 "width": 1440, "height": 900, "comparison": "pilot-1"}
```

Use `accountState: signed-out` and all three `guiGrants` for `books` or `ui` (another
authorized target bundle). For `picker`, use the fixture bundle, `accountState: pre-consent`
and an empty grant list. Give each scenario a distinct profile and template. Set the
matching host budget and `template`, then qualify the stopped template on each parent.

```sh
qk farm vm add textedit-v1 --host worker --tart-template textedit-base --gui --os macos-15.4 --toolchain xcode-16.3
qk farm vm setup textedit-v1 --host worker --from-template textedit-base --plan
qk farm vm setup textedit-v1 --host worker --from-template textedit-base --apply PLAN_ID
qk doctor --isolation --host worker --profile textedit-v1 --probe
```

Setup and the explicit probe exercise the scenario in disposable clones. Use a heavy
command lane with `"isolation": {"kind": "clean-vm", "profile": "textedit-v1"}`,
`"foreground": true`, `"display": true` and `"unlockedScreen": true`. For a freshly provisioned
profile, add `"mode": "fresh-provisioning"` to `isolation`. List `queuekeeper_mac_desktop` in the
project's `plugins`, because `display` is that plugin's setting. The profile
selects the single target. Omit `apps`. Try `qk remote run --host worker reader` before
adding the lane to a gate. With no qualified executor the run exits 78 before packaging.
A prompt or lost observation during a run gives no verdict (exit 3). Review the named
permission for the exact runner in the dedicated guest login, or rebuild the untouched
picker baseline without grants. Qualify a new stopped generation before retrying.
Never edit privacy databases, unlock the parent or grant broad file access.

## Qualifying isolated gates on dedicated Macs

The following pilot is optional. Existing native-only projects need no migration or tools.
Select the boundary according to what the test must establish.

| Environment | Starting state | Suitable for | Limits |
| --- | --- | --- | --- |
| Native | Operator's existing login and OS | Reviewed builds, physical hardware checks | Existing user and system state |
| Dedicated reusable login | Separate, persistent login on the Mac | Routine reviewed work with separate preferences | Prior runs can leave state, OS and system keychain are shared |
| `clean-vm` | Independent writable clone of an approved stopped baseline | OS and user state, disconnected guest command work | Virtual hardware, pinned guest components, disk and memory costs |

Queuekeeper protects the declared top-level lane from setup through disposal. Commands
issued independently, unrelated native lanes and host preflight run outside that boundary.
Never put personal accounts, signing keys, production credentials or real Documents in a
pilot. Guests have
[no network](user_guide.md#isolated-lanes-have-no-network).

**Before starting:** obtain explicit owner approval for each disposable installation, the
permitted changes, time window and resource budget. A reachable farm Mac is not permission.
Record macOS and CPU architecture, virtualization support, installed memory, free disk,
applicable guest licensing limits and the limit on concurrent native work. Start with one
secondary Mac and a single VM reservation. Set the [parent budget](user_guide.md#resource-budgets-for-isolated-lanes)
with a measured disk margin and memory allowance. A profile consumes existing admission slots.

Use a small committed synthetic project. The following is a mixed gate configuration for
when the profile has been qualified. Initially select only `gate` and keep
experimental lanes outside the queue until their pilot succeeds.

```json queuekeeper.json
{
  "$comment": "Settings for Queuekeeper, a local merge queue for AI agents: https://github.com/vocaro/queuekeeper",
  "schemaVersion": 1,
  "name": "isolation-pilot",
  "plugins": [],
  "lanes": {
    "gate": {"command": ["scripts/unit"], "timeout": 120},
    "guest": {"command": ["scripts/check-vm"], "timeout": 120,
              "isolation": {"kind": "clean-vm", "profile": "cli-vm-v1"}}
  },
  "queue": {"lanes": ["gate", "guest"]}
}
```

The profile name is an identifier. The `cli-vm-v1` contract has no GUI grants. Use a
distinct name for a later desktop contract.

For `scripts/check-vm`, use this executable
Python script on the approved synthetic project. Substitute a unique comparison ID for
`pilot-001` before committing. Use `scripts/unit` for a separate native-only unittest
that does not create any state. Do not run the marker script directly on a personal Mac.

```python
#!/usr/bin/env python3
from pathlib import Path
import unittest


class StartingState(unittest.TestCase):
    def test_fresh_home(self):
        marker = Path.home() / ".qk-isolation-pilot-001"
        self.assertFalse(marker.exists(), "state from an earlier attempt")
        with marker.open("x") as stream:
            stream.write("synthetic fixture\n")
        self.assertFalse(Path("fail-pilot").exists(), "deliberate pilot failure")


if __name__ == "__main__":
    unittest.main()
```

Commit the script and set its executable bit. Commit an empty `fail-pilot` file to
exercise the first attempt's failure after writing the marker. Remove that file in the
next commit and rerun. Both attempts should report one test, the first failing and the
next passing. The latter would fail if the home marker were reused. For the system-scoped
VM fixture, arrange a separate approved guest-only write and check of a unique synthetic
file through the pilot harness, with no escalation by Queuekeeper. Record whether the
system fixture check was supported; the home marker alone verifies user state.

1. On the secondary Mac, follow [Tart discovery](#setting-up-tart-on-a-vm-host). Record
   the version of a manually installed Tart. Separately, if approved on equipment without
   Tart, exercise the direct archive plan and apply; record download, verification and
   activation times. Retain the external copy unchanged. Follow [baseline setup](#preparing-and-qualifying-a-tart-baseline)
   using `cli-vm-v1` and a prepared stopped command-line base with `network: none`.
   Try an earlier compatible macOS; try assisted restore setup on macOS 27 only if the
   discovered host, guest and Tart support it. Record the actual combinations and whether
   first-boot support was detected. Password entry remains attended.
2. Inspect the profile, probe, and run the committed lane from the trusted launcher.

   ```sh
   qk farm list --environments --json
   qk doctor --check-only --json
   qk doctor --isolation --host worker --provider tart --profile cli-vm-v1 --probe --json
   qk remote run --host worker guest
   ```

   Repeat a failed and then successful attempt. In the first, create a unique marker in
   the guest home and a harmless system-scoped fixture in the disposable guest only,
   where separately authorized. The next clone must see neither. Record the exact test
   counts, distinct attempt identifiers, starting-state observations, and parent-confirmed
   absence of each clone. Check that the original stopped template has the same fingerprint.
   Compare the per-attempt `vmPerformance` phases, sampled disk observations,
   and admission and delivery durations described in
   [Running a command-line lane](user_guide.md#running-a-command-line-lane-in-a-disposable-vm). Record baseline, sampled
   clone and post-disposal disk usage, distinguishing shared allocation from available space. Compare admission with a concurrent native lane.
3. On an approved disposable sender, register the same VM contract with `--host here`
   using its own stopped template, recipe and budget. Repeat qualification and use
   `qk run --here guest`, then `qk run --offload-only guest` and `qk run guest`. Compare the
   planner and doctor, selected parent, receipt contract and slot totals. With both profiles
   paused the guest must exit 78 before the script starts. Restore only approved profiles.
4. Run the native-only gate with both registrations disabled. Then enable the qualified
   profiles and submit a mixed gate through the merge queue. During a separate disposable
   attempt interrupt the sender, reconnect, inspect the original parent and repeat the
   explicit doctor probe and repair of provably abandoned work. Use `qk queue doctor` and
   `qk queue result ID --json` for the queue entry. A failed assertion with confirmed
   cleanup is a judged failure; exit 3 is unmeasured, exit 75 is busy, and exit 78 is an
   unavailable executor. Do not retry while a prior dispatch is unresolved. A retry or
   bisect must allocate a new identity and preserve its own receipt. A zero workload
   exit alone cannot establish a pass.
5. During that VM gate compare `qk queue placement`, `qk view macs`, Farm, Now,
   `qk dashboard now`, the Codex and Claude panes and the terminal watch view. Check
   parent, profile, attempt, progress and charged slots. Follow the matching Farm link.
   After confirmed disposal the live clone should disappear, the reusable registration
   should remain, and Activity and Logs should still identify the attempt and retry.
   Compare the disabled view with the native-only display. Record unavailable surfaces.
6. Separately follow [guest desktop qualification](#qualifying-a-guest-desktop) with the
   pinned console runner, dedicated physical reference Mac, synthetic book and distinct
   pre-consent picker profile. Keep unsupported or untested capabilities unavailable.
7. Pause and drain each profile, then inspect the original parent. Repair only proven
   abandoned resources using the [doctor procedure](user_guide.md#diagnosing-environments). Repeat
   inspection before removal. For the VM example:

   ```sh
   qk farm vm pause cli-vm-v1 --host worker
   qk doctor --isolation --host worker --provider tart --profile cli-vm-v1 --check-only
   qk farm vm remove cli-vm-v1 --host worker
   ```

   Repeat for the local registration. Unregistering preserves externally managed tools
   and templates. Remove only explicitly approved QK-owned tool generations using the Tart
   removal procedure. Verify the disposable installation's original state outside the
   approved changes. Keep journals and evidence until reconciliation is complete.

Record a sanitized result for each combination in [the qualification matrix](isolation_qualification.md).
A synthetic test pass establishes the Queuekeeper protocol, not the real platform's
starting state, timings, privacy grants or disposal. Keep live qualification results separate.
