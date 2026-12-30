# The Android plugin

The Android plugin lets Queuekeeper build and test Android apps unattended. It provides an emulator pool, a runner
that builds an app's instrumented tests once and runs them on several emulators at the same time, Cargo for Rust
crates with their tests on an emulator, and reservations for physical Android phones and tablets.

It is optional, and the core runs without it. It builds on the [mobile plugin](../../../mobile/src/queuekeeper_mobile/README.md),
which it shares with the [Apple plugin](../../../apple/src/queuekeeper_apple/README.md). A project may list both.
It was developed against the Android SDK's command-line tools, emulator 36 and Android 16 (API 36) arm64 images on
an Apple silicon Mac. Its physical-device paths were tried on 2026-12-09 on one phone, a Xiaomi 14T (HyperOS 1.0,
Android 14), over a cable and over Wi-Fi ([what they did](#what-a-real-phone-did)); no Pixel, Samsung or tablet has
been tried.

## Setting it up

```json
"plugins": ["queuekeeper_android"],
"emulatorPool": "Example",
"android": {"directory": "android", "module": "app", "variant": "debug"}
```

`android.directory` is the Gradle project's folder, the one with `gradlew`. If it's left out, the checkout's root is
used. `module` is the application module, and `variant` its build variant. `gradleArguments` adds words to every
Gradle command.

## Emulator pool

A script that starts an emulator under a fixed AVD name, or relies on adb's single-device default, ends up on an
emulator another agent is using. The pool gives each run its own.

- **Taking an emulator.** `qk android emulator-pool take --device pixel_8 --purpose "reader tests"` reserves a free
  member of that kind, or creates one. It resets the member, starts it headless on a console port of its own, waits
  for the boot to finish, and prints its AVD and adb serial. Every command names that serial with `adb -s`.
- **Warmed templates.** A new image's first boot takes minutes. The pool boots one template per kind once, turns
  off the window, transition and animator animations, as instrumented tests expect, and shuts it down. Each member
  is an APFS copy-on-write clone of the template, so it boots in seconds and starts as the template left it.
- **Releasing.** `qk android emulator-pool release --serial emulator-5556 --outcome "..."` stops the emulator,
  confirms adb no longer lists it, and releases the reservation. An emulator that does not stop keeps its
  reservation for recovery.
- **Agents take from the pool too.** `qk agents setup`
  [tells them so](../../../../doc/user_guide.md#tell-your-agents) when the project sets `emulatorPool`.
- **Stopped runs.** When Queuekeeper stops `qk android emulator-tests` or `qk android cargo`, for a stall, at a time
  limit or because you stopped it, the run ends its own adb commands and its build, then releases its emulators, for
  up to two minutes. A run that is killed before it can finish leaves its members reserved. The next run or
  `emulator-pool take` that needs an emulator from that pool on that Mac releases each one once the run's process, the
  emulator and every process that names the AVD or serial have ended. It stops nothing: a member whose emulator still
  runs waits for a reap, and one that `emulator-pool take` reserved for a session is left alone.
- **Reaping an abandoned member.** `qk android emulator-pool reap --dry-run` checks this Mac's named pool. Run it
  without `--dry-run` to stop and release an emulator at least two hours old when its reservation has expired, its
  recorded holder processes have ended and no process still names its AVD, serial or owner. The reaper checks the
  recorded process owns the console connection, asks that console for its AVD name, and sends the stop down the same
  connection. The reservation stays held until the recorded process, emulator ports and adb listing all confirm it
  stopped. A run's member whose run and emulator have both ended is released at once, without the two hours, the
  expiry or the search for its owner. `qk android emulator-pool reap --farm --dry-run` runs the same checks on this
  Mac and every active farm Mac for that pool. A Mac needs a Queuekeeper checkout with this command in its configured checkout directory.
  Unchecked Macs are named in the report and make the command exit unsuccessfully. A Mac whose AVD folder cannot be
  read, or is missing while its record holds an unreleased member, is unchecked; only a Mac whose inventory was read
  reports no members. To act on a report, run `qk android emulator-pool reap` on the Mac that owns the emulator,
  where it checks ownership again before attempting a stop.

Members are AVDs named `POOL_LABEL_N`, such as `Example_Pixel_8_API_36_2`. Each is keyed by that name in the
[device record](../../../../doc/user_guide.md#taking-a-device). Each Mac has its own pool.
`qk android emulator-pool list` names the emulators that adb can identify. If adb is unavailable or a listed
emulator does not identify itself, other members show an unknown emulator state. A member absent from
a complete listing is reported as `not listed by adb`.

From an Android-enabled checkout, `qk disk` measures the host's known pool members and templates, emulator test
logs in the main project checkouts, and Gradle's caches and wrapper distributions. Pool rows show the recorded
reservation or the time since release when available. These items are kept by `qk disk --delete`.

### Private test devices

Use `qk disk --only android-test-avds --dry-run` to preview disposable API 35 devices left by
StaticSVG's animation client and Donner test runners. Replace `--dry-run` with `--delete` to
recheck each device and remove its private `.avd` and matching `.ini` after a verified shutdown
and an hour of inactivity. Logs and Android user files stay. See the
[disk checks](../../../../doc/user_guide.md#taking-the-inventory).

### Deleting unused members

The pool's retention policy is on by default after live qualification on both farm Macs ([#245](https://github.com/vocaro/queuekeeper/issues/245)):

- Delete a pool member that has not been used for 14 days.
- Never delete the pool's last template.
- Delete only on a Mac whose AVD inventory reads as verified.
- Record every deletion.

`qk android emulator-pool reap` applies the policy on the Mac it runs on. `--dry-run` lists each member the policy
would delete, with its last-use evidence. A member whose last use cannot be shown reliably is listed as kept. The
farm dry run, `reap --farm --dry-run`, reports the same for every active farm Mac. A dry run also reports the
recorded release and newest file modification time for recently released members that are still within the retention
window. To opt out of deletion, add this key to the project's `queuekeeper.json`:

```json
"emulatorRetention": {"deleteUnused": false}
```

While deletion is off, reaping still stops and releases abandoned emulators and reports members it would delete,
with the note `emulatorRetention.deleteUnused is off`. `unusedDays` is 14 if it's left out. A member is deleted
only if all of these hold:

- Its reservation is released. No other reservation names its AVD, and its AVD folder and pointer are its own.
  The AVD identifies itself by `AvdId` in `config.ini`, or, for newer SDKs that omit it, matching `avd.id` and
  `avd.name` in the emulator's `hardware-qemu.ini` after a boot.
- Its last use is more than `unusedDays` ago. Last use is the later of the recorded release and the newest
  change to its files. If the files changed more than five minutes after the release, the member was used outside
  the record, so it is kept. A missing or unreadable release time also keeps it, as does a release earlier than
  its reservation.
- adb's listing is complete and doesn't show its emulator. Its recorded emulator process and ports are shown
  stopped, and no process names it.

A template is deleted the same way. Its own use and every member's use count toward its last use, and no member
of its kind may remain. If every template in the pool would go, the most recently used one is kept. Each
deletion takes a reservation at the revision its evidence was read at, so a member taken in the meantime is
kept. It checks the emulator again and appends a `deleting` line to `~/.android/queuekeeper-emulator-deletions.jsonl`
before removing anything. That line holds the AVD, its path, the reason and its last-use evidence. A `deleted`
line follows once both the folder and the pointer are confirmed gone. If the line cannot be written, nothing is
deleted. If a deletion cannot be confirmed, its reservation is kept for recovery and the command exits 1.

`qk android emulator-pool prune --avd NAME --dry-run` checks one local member without removing any files. The check
keeps templates, the lowest-numbered member of a kind, and members whose last reservation kept state or was released
within an hour. It requires a verifiable AVD directory, reservation, and local liveness readings. Passing the check
describes the available evidence at that moment. Android does not supply the simulator pool's separate last-use
reading, and this command only reports the time since the last Queuekeeper release.

## Emulator tests

```sh
qk android emulator-tests --device pixel_8 --device pixel_tablet
```

This builds the app and its test APK once with the project's Gradle wrapper. Each device kind gets its own pool
emulator, and the kinds run at the same time. For each kind it installs both APKs and runs `am instrument -r -w`,
reading each test's outcome as it streams.

- `--shards N` spreads one kind's test classes across N emulators. Shards are packed by how long each class took in
  the last run, the same way `qk apple simulator-tests --shards` packs them.
- `--repeat N` runs everything N times on fresh emulators from the one build.
- `--class CLASS[#METHOD]` limits the run to particular tests, and `--argument KEY=VALUE` passes an instrumentation
  argument.
- Each kind's outcome is reported on its own line as `Executed N tests, with K tests skipped`, which a lane counts.
  The run fails if any kind failed. It is unmeasured if any kind was: an emulator that did not boot, an
  instrumentation that crashed mid-test, or a run in which no test ran.

Each kind's per-test outcomes and seconds are kept in the lane's `results/emulator-tests/KIND.json`.
`qk run` prints them when the lane finishes, after bringing the results back if it ran on another Mac.

### Recording a function map

A lane that runs `qk android emulator-tests` and sets `testMap` records, in each whole passing run, which Kotlin and
Java functions each test class entered (vocaro/queuekeeper#492;
[what the map does](../../../../doc/user_guide.md#test-classes-chosen-by-a-function-map)):

```json
"androidTest": {"command": ["python3", "scripts/qk", "android", "emulator-tests", "--device", "pixel_8"], "testMap": true}
```

`qk run` adds `--record-coverage FOLDER`. The build then has JaCoCo coverage on, from a Gradle init script of
Queuekeeper's own, so the project's Gradle files need no change. The first device kind runs each test class in an
instrumentation of its own (`-e coverage true`), which writes one execution file per class, and any other kind runs as
it does without recording. Turning the files into a map needs JaCoCo's command line: name `jacococli.jar`, the
`-nodeps` one, in `QUEUEKEEPER_JACOCO_CLI`; one already in `~/.gradle/caches` is found. Without it the run passes and
records no map, and the gate stays whole. `--record-coverage` takes no `--shards`, `--repeat`, `--class` or `--skip-class`.

A gate narrowed by the map runs `qk android emulator-tests --skip-class pkg.Class` for each class the batch does not
reach, which the runner receives as `-e notClass` (merged with a `notClass` given to `--argument`). Classes the map
has not seen run. If that leaves no class for `--shards` to share out, for example because the batch deletes the
only class it reaches, the run passes with no test run, and each shard's line says `no test ran` and that
`--skip-class` left them all out.

Each covered method becomes a function spanning the lines of its class file's line table, in the file in the
checkout (Kotlin code inlined from another file is credited to that file, by the class's SMAP). A signature, a closing
brace, a property initializer or a class header lies outside every function, so a change there reaches every class that
entered anything in the file. Resources, the manifest, Gradle and ProGuard files, and generated sources' inputs are
read by no class, so a change to one runs the whole lane. A class that left no coverage, or whose source file the
checkout holds twice, always runs.

### JVM unit tests

Use `qk android gradle-tests` instead of running the Gradle `Test` task directly to opt into the same map. For
example, `qk android gradle-tests --task :app:testDebugUnitTest` runs that task; by default the task comes from
`android.module` and `android.variant`. Set the lane's `testMap` to true. Gradle's init script collects the ordinary
run’s test classes and records each class in its own invocation with JaCoCo. Recording is slower than an ordinary
run and requires the JaCoCo CLI described above. The narrowed run uses `--skip-class` to exclude known classes only.

Robolectric tests are recorded too (vocaro/queuekeeper#634). Robolectric loads the app's classes in a class loader of
its own that names no code source, and JaCoCo leaves such classes out unless told not to, so the recording sets the
agent's `includeNoLocationClasses` and excludes `jdk.internal.*`. The project's Gradle files need no change.

- A change to a resource, an asset, the manifest or `robolectric.properties` runs the whole lane.
- A class whose runtime coverage is missing or cannot be matched to the compiled class files always runs. That
  includes a test class that has Robolectric rewrite the app's own classes, as `@Config(instrumentedPackages)` does,
  since what then ran is not what was compiled.
- A function's lines start at its first statement, not its signature. A change to its first or last statement counts
  as outside it, so a function of one or two lines never narrows a change to itself alone: such a change runs every
  class that entered anything in the file.

## Cargo builds for Android

`qk android cargo` runs Cargo with the Android NDK's compilers, and runs what it builds on an emulator of the
project's pool. Everything after it goes to Cargo:

```sh
qk android cargo test --manifest-path src/Cargo.toml --locked
qk android cargo build --release --target x86_64-linux-android
```

- **The compilers.** For each of Rust's four Android targets it names the NDK's linker, C and C++ compilers and
  archiver to Cargo and to the `cc` crate. The target is `aarch64-linux-android` unless `--target` or
  `CARGO_BUILD_TARGET` names another.
- **Rust** comes from rustup when the Mac has it, even where Homebrew's own Rust is first on the `PATH`, since only
  rustup installs Android's targets (`rustup target add aarch64-linux-android`) and follows a `rust-toolchain.toml`.
  `CARGO` names another Cargo.
- **The emulator** is taken for the first program Cargo runs, once everything is built, and released when Cargo ends.
  `build` and `test --no-run` take none. `--device` and `--image`, before Cargo's command, choose another kind.
- **The status** is Cargo's, or 3 (unmeasured) when there is no NDK, or when the emulator or adb failed and no
  program did. A program's status is the one the emulator's shell recorded. adb's own does not tell the two apart: it
  exits 255 when it loses the emulator during a run and 1 when the emulator is gone, which a program can do too.
- **Admission.** Started by hand, it is admitted first, as `qk android emulator-tests` is, and may run on another Mac.
  It stays on this one while your shell sets a variable that `pass` names, since a shell's variables do not go to
  another Mac, and says which. So it does after `qk admit --`, but not inside a script, as in `sh -c`, which is not
  read. To let it run on either, give a value that holds on both in the command:
  `qk admit -- env NAME=VALUE qk android cargo test`. `qk remote admit` sends it to the other Mac all the same, and
  warns with the names of the variables. A lane that runs it cannot be sandboxed.

A project says what it builds with and what its programs need:

```json
"emulatorPool": "Example",
"android": {"cargo": {
  "ndk": "29.0.14206865",
  "api": 24,
  "files": ["tests/fixtures"],
  "environment": {"EXAMPLE_REPOSITORY": "{checkout}"},
  "pass": ["EXAMPLE_*"]
}}
```

| Key | What it says | When left out |
|---|---|---|
| `ndk` | The NDK's whole version. Every SDK folder on the Mac is searched, since Android Studio and Homebrew keep one each | `ANDROID_NDK_HOME`'s, or the newest installed |
| `api` | The API level to build for. `--api` before Cargo's command changes it for one run | 24 |
| `files` | Files and folders of the checkout to copy to the emulator | None are copied |
| `environment` | Variables the programs always get. `{checkout}` is the copy of the checkout on the emulator | None |
| `pass` | Variables the programs get from the shell that starts the command, by name or as `PREFIX_*`. While one is set, a command started by hand or with `qk admit` stays on this Mac. One that holds the path of a file or folder has it copied, and names the copy | Only `RUST_*`, which always pass |

A program starts in its package's folder in the copy of the checkout, as Cargo starts it on this Mac, so a test that
opens `tests/fixtures/a.json` finds it there once `files` names it. A path compiled into the program, as
`env!("CARGO_MANIFEST_DIR")` is, names a folder on the Mac. A program that needs a shared library, such as
`libc++_shared.so`, does not find it on the emulator.

### Why debug builds carry line tables alone

A Rust crate's test programs are far larger for Android than for macOS. Cargo's debug build links all of its debug
information into each Android program. On macOS that information stays in the object files, since Cargo's
[`split-debuginfo`](https://doc.rust-lang.org/cargo/reference/profiles.html#split-debuginfo) is `unpacked` there. In
math-motif on 2026-12-26, the same 54 test programs averaged 92 MB for `aarch64-linux-android` and 14 MB on macOS.
Debug information and symbols made up about 90% of an Android one.

So `qk android cargo` sets `CARGO_PROFILE_DEV_DEBUG=line-tables-only`, unless the variable is set already, or
`Cargo.toml` or `.cargo/config.toml` gives `debug` for `profile.dev`. In a script that runs Cargo with the NDK
itself, set it where every Android build goes through:

```sh
export CARGO_PROFILE_DEV_DEBUG="${CARGO_PROFILE_DEV_DEBUG:-line-tables-only}"
cargo test --target aarch64-linux-android
```

Clean builds of math-motif's tests for `aarch64-linux-android` took:

| `CARGO_PROFILE_DEV_DEBUG` | Whole build | Its 55 test programs | A panic's backtrace names |
|---|---|---|---|
| `full`, Cargo's default | 6.55 GiB | 4.65 GiB | functions, files and lines |
| `line-tables-only` | 2.85 GiB | 1.76 GiB | functions, files and lines |
| `none` | 1.48 GiB | not recorded | functions alone |

- **For a debugger**, run the same command with `CARGO_PROFILE_DEV_DEBUG=full`, which brings everything back.
- **Release builds** have a profile of their own, which this leaves alone. The library math-motif packages was the same
  to the byte with the setting and without it.
- **Set it in one place.** Cargo treats each value as a build of its own. Changing the value in one target folder
  compiles the crates again and keeps both results, so a build that misses the setting adds its full size to the folder.
- **Speed.** No faster build or test run has been established.

## Physical devices

An Android phone is reserved in the same record as an iPhone, under its adb serial, and goes through the same
`qk devices` and `qk devices pass` commands. The first reservation records the device:

```sh
qk devices reserve AndroidPhone --owner S --revision 0 --purpose "..." --release-by T --device 33041FDH2000QK
qk devices run AndroidPhone -- env ANDROID_SERIAL=33041FDH2000QK ./gradlew --no-daemon connectedDebugAndroidTest
```

Gradle's `connectedAndroidTest` runs on every device adb lists, so the command names its device with
`ANDROID_SERIAL`. A command run under a reservation that names another device's serial is refused. A device's serial is case-sensitive,
and the record keeps it exactly as adb prints it.

Pass `--no-daemon` for a Gradle command under `qk devices run`. A reusable Gradle daemon started by the
command can stay alive after the tests finish, so Queuekeeper waits 60 seconds before stopping it. If Gradle
needs a single-use daemon with `--no-daemon`, that daemon exits when the build ends.

### Notifications

A notification that arrives mid-run moves TalkBack's focus and puts private text on screen. Unlike an iPhone, an
Android phone needs no setup by the owner:

- Reserving or taking a device turns on Do Not Disturb (priority only) with `adb shell cmd notification set_dnd`
  and reads `zen_mode` back to confirm it. Releasing the device restores the mode it found. A device already in Do
  Not Disturb is left as it is.
- `devices run` watches the device's event log (`adb logcat -b events`) during the run. A notification from another
  app, or one that sounded or vibrated, makes the run unmeasured, and the run is repeated once. An alert with no flag
  set, and the summary Android posts over an automatic group, count nothing.

On the Xiaomi 14T a notification logs `notification_enqueue` from its package, and with Do Not Disturb off also
`notification_alert`, and `logcat -b events -v epoch -T 1` is accepted. With Do Not Disturb on (priority only) the
enqueue is still logged and the alert is not, so a notification from another app still makes the run unmeasured.
Xiaomi's own apps, `com.miui.securitycenter` and `com.miui.cleaner`, posted notifications around installs that the
phone was refusing, and a Gradle run was unmeasured by them twice over. The message names the first package: `the first
notification_enqueue from com.miui.cleaner`. No install by Gradle succeeded there, so whether a successful one draws
them too is not known.

A Redmi 14C on Android 16 logs `notification_alert` with every flag 0 under Do Not Disturb, with no banner shown, and
adds an enqueue flagged `AUTOGROUP_SUMMARY` once it groups a package's notifications. Neither counts: a notification
that the run's own app posted leaves the run measured.

### TalkBack

`talkback.py` reads and restores TalkBack's two secure settings. A run that turns TalkBack on can use
`talkback.preserved(serial)` to put it back afterward.

### What a real phone did

Tried first, on 2026-12-09, on a Xiaomi 14T (model 2406APNFAG), HyperOS 1.0, Android 14 (API 34), adb 37.0.3 on
macOS 27.2, over a cable and over Wi-Fi, by address and by wireless-debugging service name (vocaro/queuekeeper#243).

- **Naming.** The cable serial, 16 letters and digits, is a physical device and is recorded as adb prints it. After
  `adb tcpip 5555` and `adb connect ADDRESS:5555` the same phone also listed as an address, which is a physical device
  reached over the network (transport `tcp`). With Wireless debugging turned on, `adb mdns services` listed the phone
  as `adb-SERIAL-xxxx._adb-tls-connect._tcp` at an address and port of its own, and `adb connect` to either that
  address or the service name connected with no `adb pair`; this Mac's key had been accepted over the cable earlier. The
  service name is a physical device whose serial number is the part after `adb-`, listed as `network` beside the
  cable, and `devices reserve --device` and `devices run` took it. A record that holds the same phone under two keys
  refuses a command that names the service name, since the cable serial appears in it.
- **Reserving, taking and releasing.** Reserving or taking the phone set Do Not Disturb to priority and `zen_mode`
  read priority at once, after reading off. Releasing it put `zen_mode` back to off. A phone already in priority was
  left as the owner's, over the cable and over Wi-Fi. Reserving a serial that adb does not list succeeds and says that
  its notifications are not silenced.
- **Health.** A device pass on a serial adb does not list is unmeasured with `adb does not list NAME (SERIAL)`, for a
  cable serial and for an address after `adb disconnect`. After the owner tapped Revoke USB debugging authorizations
  and the adb server restarted, adb listed the phone `unauthorized` and the refusal read `NAME has not authorized this
  Mac for USB debugging: the owner accepts the prompt on it`; accepting the prompt with Always allow listed it as a
  device again. The `offline` refusal has not been tried on hardware.
- **Watching a run.** A notification posted by `adb shell cmd notification post` while a command ran made `devices
  run` report it unmeasured and run the command once more, over the cable and over Wi-Fi, by address and by service
  name. See Notifications above for
  the events the phone logged.
- **Reach.** `qk devices status` named the phone before it was recorded (`Seen, not in the record and not declared:
  SERIAL (android, 2406APNFAG, named 'degas')`) and, once declared, which Mac reaches it and how (`by cable`, `by
  network`); an address with no adb connection read `Reached by no Mac`. `qk doctor` reported nothing wrong with a
  declared phone that a Mac reached.
- **TalkBack.** The phone's TalkBack is `com.google.android.marvin.talkback/.TalkBackService`, the name `talkback.py`
  uses, and both settings read `null` and `0`. Writing them was refused: see below.

#### A second phone: Redmi 14C

Tried on 2026-12-09 on a Redmi 14C (model 2409BRN2CY), HyperOS 3.0, Android 16 (API 36), over a cable, with the 14T
attached beside it (vocaro/queuekeeper#243).

- Its serial listed and was read as a physical device, `health` passed it and refused an absent serial, and
  `devices reserve`, `devices run` and `qk devices pass` took it.
- Reserving it set Do Not Disturb to priority and releasing it put `zen_mode` back to off.
- A notification posted during a run made the run unmeasured and ran it once more.
- TalkBack's two settings read `null` and `0`. Writing them was refused, and so was installing an app: see below.

#### A third phone: Redmi 13

Tried on 2026-12-10 on a Redmi 13 (model 24040RN64Y), HyperOS 3.0, Android 16 (API 36), over a cable, with Install via
USB and USB debugging (Security settings) on and no SIM card in it (vocaro/queuekeeper#243).

- Its serial, fifteen lowercase letters and one digit, was refused as a name until this was fixed.
- `talkback.py` turned TalkBack on, read it back with the service bound, and `preserved` put both settings back. The
  first time TalkBack is switched on it opens its tutorial over the screen, which putting the settings back leaves
  there.
- Each install showed an Allow prompt until the owner chose to have the choice remembered, and an unanswered one
  refused the install.
- `./gradlew connectedDebugAndroidTest` under `devices run` ran its tests. A notification posted during the first
  attempt made it unmeasured, and the rerun saw none and returned 0. Other attempts were unmeasured by notifications
  from `com.xiaomi.finddevice` and `com.xiaomi.discover`.
- Moved to another Mac, it was listed by `qk devices status` on the first as reached by that Mac, `by cable`, once
  macOS there was allowed to connect it.

#### What a Xiaomi phone needs

Xiaomi's HyperOS stops adb from doing several things unless the owner allows them in Developer options, and an
unattended run is stopped by each:

- **`Install via USB`** must be on, and every `adb install` then still shows an Allow prompt on the phone
  (`com.miui.securitycenter`, `AdbInstallActivity`) that the owner must tap within a few seconds. Without it, or
  unanswered, the install fails with `INSTALL_FAILED_USER_RESTRICTED: Install canceled by user`.
- **`USB debugging (Security settings)`**, which Xiaomi words as allowing permissions to be granted and input to be
  simulated through USB debugging, must be on for `adb install -g`, which Gradle's connected-test runner and
  `adb.install` use (`INSTALL_GRANT_RUNTIME_PERMISSIONS`), for `settings put secure ...`, which TalkBack's
  `write` uses, and for `input`. Without it each fails with `SecurityException: Permission denial, must have one of:
  [android.permission.WRITE_SECURE_SETTINGS]` or its sibling. Xiaomi may ask for a Mi account to turn it on.
- **A SIM card** is asked for before the Redmi 14C turns on either of those two settings. Without one neither turns
  on, so that phone cannot take an unattended install or a TalkBack write. The Redmi 13 had both on without one.
- **Android Gradle Plugin 9.5's connected-test runner** printed `AndroidTestRunner failed on SERIAL` when it could
  not install, and still ended the build in success with no test run. `devices run` now reports that as unmeasured.
- **Xiaomi's own apps** (`com.miui.securitycenter`, `com.miui.cleaner`) posted notifications around installs the 14T
  refused, which left a Gradle run unmeasured twice. The watch counts them like any other app's.
- **`adb reconnect`** made the phone vanish from adb until the adb server was restarted (`adb kill-server`). Use
  `adb usb` to restart the phone's adbd instead; the phone listed again within two seconds.
- **`adb shell svc power stayon true`** is killed on the phone. The owner turns on Stay awake in Developer options,
  or raises the screen's sleep time, so that a prompt is not missed.

## Requirements

- The Android SDK command-line tools, platform-tools, the emulator, and a system image:

  ```sh
  brew install openjdk@21
  brew install --cask android-commandlinetools
  JAVA_HOME="$(brew --prefix openjdk@21)/libexec/openjdk.jdk/Contents/Home" \
      sdkmanager --install "platform-tools" "emulator" "platforms;android-36" "build-tools;36.0.0" \
      "system-images;android-36;google_apis;arm64-v8a"
  ```

- A JDK 17 or later for Gradle and `avdmanager`. Queuekeeper finds the SDK through `ANDROID_HOME`, then
  `ANDROID_SDK_ROOT`, then `~/Library/Android/sdk` and Homebrew's location. `qk doctor` says what is missing.
  Install JDK 21 with `brew install openjdk@21` on this Mac or `qk remote setup openjdk@21 --host NAME`
  on another farm Mac. The plugin uses `JAVA_HOME`, a JDK registered with macOS, or Homebrew's keg-only
  JDK 21 in that order. Homebrew's JDK needs no system-wide Java registration.
- On a farm, `qk doctor` compares the installed revisions of platform-tools, the emulator and system images.
  Differences are errors. A Mac whose SDK inventory could not be read is listed under `unchecked`. Use
  `sdkmanager --list_installed` on the Macs to check which revisions need to be aligned.

### Copy accepted SDK licenses to a build Mac

Google supports copying the SDK's `licenses/` files from a Mac that already accepted the
agreements. Use the actual SDK directories on both Macs. [Android SDK setup](https://developer.android.com/studio/intro/update#download-with-gradle)

In a linked worktree, copy the accepted files into a non-ignored directory. Queuekeeper sends
that directory as part of the checkout snapshot. Set `SOURCE_SDK` to the source SDK directory,
then name the destination SDK directory on the build Mac in the last argument:

```sh
mkdir accepted-sdk-licenses
cp "$SOURCE_SDK"/licenses/* accepted-sdk-licenses/
qk remote admit --host worker -- sh -eu -c '
  sdk=$2
  test -d "$sdk"
  mkdir -p "$sdk/licenses"
  for record in "$1"/*; do
    destination="$sdk/licenses/${record##*/}"
    if [ ! -e "$destination" ] && [ ! -L "$destination" ]; then
      cp -n "$record" "$destination"
    fi
    if ! cmp -s "$record" "$destination"; then
      printf "Review the differing SDK license record %s on this Mac.\n" "$destination" >&2
      exit 1
    fi
  done
' sh accepted-sdk-licenses /path/to/build-mac-sdk
```

The admitted command copies missing files and verifies that the destination has matching
contents. It stops on a differing record and preserves that file for review. Pass the files
as checkout inputs. A fingerprint written inline in the command can look like an older
iPhone's hardware UDID and require a reservation. After the dispatch finishes, remove the staged
directory from this worktree.
