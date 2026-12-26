"""The Android recorder of the function map (vocaro/queuekeeper#492): which Kotlin and Java functions each instrumented
test class entered, from JaCoCo's execution data, in the map's format (queuekeeper.plugins.Recorder).

A lane that sets testMap and runs `qk android emulator-tests` records. The core adds `--record-coverage FOLDER` to a
whole run; the run builds the app with coverage on (emulator_tests.coverage_script), runs each test class in an
instrumentation of its own with `-e coverage true`, which leaves one JaCoCo execution file for the class, and pulls each
file into FOLDER with a `recording.json` that names the files, the class files they were recorded against and the
checkout.
A lane running `qk android gradle-tests` uses the same manifest, produced by a Gradle JVM Test task.

`read` turns that into the map. JaCoCo's command line (`jacococli.jar report --xml`) says which methods of which
classes each execution file covered. It does not say where a method ends, so each covered method's lines come from its
class file's LineNumberTable, and, for Kotlin code inlined from another file, from the class file's SMAP
(SourceDebugExtension), which maps the lines of the class file to the lines of the files it was inlined from. A method
spans its first and last line of the table. Selection treats a function's own first and last line as outside it
(function_map.Reach.source), so a signature, a closing brace or a line between two of a constructor's initializers falls
back to every class that entered anything in the file.

A class that left no execution file, a source file the checkout holds more than once and a class file that cannot be
read make the class opaque, which always runs. A source file the checkout does not hold (generated code) is left out of
the class's functions: a change to what generates it is a path no class read, which runs the whole lane.
"""
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import xml.etree.ElementTree as ET
import zipfile

from queuekeeper import plugins
from . import sdk

FOLDER = "android-coverage"
MANIFEST = "recording.json"
CLI_VARIABLE = "QUEUEKEEPER_JACOCO_CLI"     # the path of jacococli.jar, the one with its dependencies (-nodeps)
GRADLE_CACHE = "~/.gradle/caches/modules-2/files-2.1/org.jacoco/org.jacoco.cli"
SOURCES = (".kt", ".java")
REPORT_SECONDS = 300


class Unreadable(ValueError):
    """A class file or an SMAP that is not what the Java class file format says."""


# A class file, read as far as methods' line tables, the source file's name and the SMAP.
def parse_class(data):
    """{"smap": text or None, "methods": {(name, descriptor): [line, ...]}} of a class file's bytes."""
    try:
        return _parse_class(memoryview(data))
    except (struct.error, IndexError, UnicodeDecodeError) as error:
        raise Unreadable(f"not a class file: {error}") from None


def _parse_class(data):
    if bytes(data[:4]) != b"\xca\xfe\xba\xbe": raise Unreadable("not a class file: no magic number")
    count, = struct.unpack_from(">H", data, 8)
    at, pool, slot = 10, {}, 1
    while slot < count:
        tag = data[at]
        if tag == 1:
            size, = struct.unpack_from(">H", data, at + 1)
            pool[slot] = bytes(data[at + 3:at + 3 + size])
            at += 3 + size
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18): at += 5
        elif tag in (5, 6): at, slot = at + 9, slot + 1
        elif tag in (7, 8, 16, 19, 20): at += 3
        elif tag == 15: at += 4
        else: raise Unreadable(f"unknown constant pool tag {tag}")
        slot += 1

    def text(index):
        return pool[index].decode("utf-8", errors="replace")

    at += 6
    interfaces, = struct.unpack_from(">H", data, at)
    at += 2 + 2 * interfaces

    def attributes(at):
        found = []
        number, = struct.unpack_from(">H", data, at)
        at += 2
        for _ in range(number):
            name, size = struct.unpack_from(">HI", data, at)
            found.append((text(name), data[at + 6:at + 6 + size]))
            at += 6 + size
        return found, at

    for _ in range(2):    # fields, then methods
        members = []
        number, = struct.unpack_from(">H", data, at)
        at += 2
        for _ in range(number):
            _, name, descriptor = struct.unpack_from(">HHH", data, at)
            found, at = attributes(at + 6)
            members.append((text(name), text(descriptor), found))
    methods = {}
    for name, descriptor, found in members:
        lines = []
        for kind, body in found:
            if kind != "Code": continue
            size, = struct.unpack_from(">I", body, 4)
            inner = 8 + size
            handlers, = struct.unpack_from(">H", body, inner)
            inner += 2 + 8 * handlers
            number, = struct.unpack_from(">H", body, inner)
            inner += 2
            for _ in range(number):
                name_index, length = struct.unpack_from(">HI", body, inner)
                if text(name_index) == "LineNumberTable":
                    entries, = struct.unpack_from(">H", body, inner + 6)
                    lines += [struct.unpack_from(">HH", body, inner + 8 + 4 * entry)[1] for entry in range(entries)]
                inner += 6 + length
        methods[(name, descriptor)] = lines
    smap = None
    for kind, body in attributes(at)[0]:
        if kind == "SourceDebugExtension": smap = bytes(body).decode("utf-8", errors="replace")
    return {"smap": smap, "methods": methods}


class Smap:
    """What a class file's SMAP says: which line of which file each line of the class file stands for."""
    ENTRY = re.compile(r"(\d+)(?:#(\d+))?(?:,(\d+))?:(\d+)(?:,(\d+))?")

    def __init__(self, text):
        self.files, self.ranges = {}, []   # file id -> (name, directory); (first output line, last, file id, input line)
        if not text: return
        lines = text.splitlines()
        if not lines or lines[0].strip() != "SMAP": raise Unreadable("an SMAP does not start with SMAP")
        section, current = None, 1
        index = 0
        while index < len(lines):
            line = lines[index].strip()
            index += 1
            if line == "*F": section = "F"
            elif line == "*L": section = "L"
            elif line.startswith("*"): section = None
            elif section == "F":
                if not line.startswith("+"): continue    # the lines of a file without a path name just the file
                number, name = line[1:].split(None, 1)
                path = lines[index].strip() if index < len(lines) else ""
                index += 1
                self.files[int(number)] = (name, path.rpartition("/")[0])
            elif section == "L":
                found = self.ENTRY.fullmatch(line)
                if not found: raise Unreadable(f"an SMAP line mapping that is not one: {line!r}")
                first, file_id, repeat, output, increment = found.groups()
                current = int(file_id) if file_id else current
                repeat, increment = int(repeat or 1), int(increment or 1)
                self.ranges.append((int(output), int(output) + repeat * increment - 1, current, int(first), increment))

    def place(self, line):
        """(file id, line in that file) for a line of the class file, the file id 1 being the class's own source, or
        None for a line no mapping covers."""
        for first, last, file_id, start, increment in self.ranges:
            if first <= line <= last: return file_id, start + (line - first) // increment
        return None


# JaCoCo's report, and where the checkout holds a source file.
def jacoco_cli():
    """The path of jacococli.jar to run, or raise ValueError saying how to supply it."""
    named = os.environ.get(CLI_VARIABLE)
    if named:
        if not Path(named).is_file(): raise ValueError(f"{CLI_VARIABLE} names {named}, which is no file")
        return Path(named)
    found = sorted(Path(GRADLE_CACHE).expanduser().glob("*/*/org.jacoco.cli-*-nodeps.jar"))
    if found: return found[-1]
    raise ValueError(f"no JaCoCo command line to read the coverage with: name jacococli.jar, the -nodeps one, in "
                     f"{CLI_VARIABLE}")


def report(cli, execution, classfiles, destination):
    """Write JaCoCo's XML report of one execution file against classfiles, a list of folders, to destination."""
    java_home = sdk.java_home()
    java = str(Path(java_home) / "bin/java") if java_home else "java"
    command = [java, "-jar", str(cli), "report", str(execution), "--xml", str(destination)]
    for folder in classfiles: command += ["--classfiles", str(folder)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=REPORT_SECONDS)
    if done.returncode != 0: raise ValueError(f"jacococli report exited {done.returncode}: {done.stderr.strip()[-300:]}")
    if "does not match" in (done.stdout + done.stderr) or "do not match" in (done.stdout + done.stderr):
        raise ValueError("JaCoCo execution data does not match the compiled classes")


def covered(xml_path):
    """{class name with slashes: (source file name, [(method name, descriptor)])} of the methods the report says had an
    instruction run."""
    found = {}
    for package in ET.parse(xml_path).getroot().iter("package"):
        for each in package.iter("class"):
            methods = []
            for method in each.iter("method"):
                counter = next((c for c in method.iter("counter") if c.get("type") == "INSTRUCTION"), None)
                if counter is not None and int(counter.get("covered", "0")) > 0:
                    methods.append((method.get("name"), method.get("desc")))
            if methods: found[each.get("name")] = (each.get("sourcefilename"), methods)
    return found


class Sources:
    """The checkout's Kotlin and Java files by the name a class file gives them: a package's folder and a file name."""
    def __init__(self, root, listing=None):
        self.root = Path(root)
        if listing is None:
            done = subprocess.run(["git", "-C", str(self.root), "ls-files", "-z"], capture_output=True, text=True,
                                  timeout=120)
            if done.returncode != 0: raise ValueError(f"git ls-files exited {done.returncode}")
            listing = [path for path in done.stdout.split("\0") if path.endswith(SOURCES)]
        self.listing = listing

    def find(self, directory, name):
        """The paths of the files called name that sit in a folder ending in directory (no slash at either end)."""
        suffix = f"{directory}/{name}" if directory else name
        return [path for path in self.listing if path == suffix or path.endswith("/" + suffix)]


def functions(each, found, classfile, sources):
    """([[path, name, first, last]], opaque) of the covered methods of one class: each is the class's name with
    slashes, found the (source file name, methods) of it, classfile the parsed class file."""
    name, methods = found
    directory = each.rpartition("/")[0]
    smap = Smap(classfile["smap"])
    entries, opaque = [], False
    own = sources.find(directory, name) if name else []
    if len(own) > 1: opaque = True
    shown = each.replace("/", ".")
    for method, descriptor in methods:
        by_file = {}
        for line in classfile["methods"].get((method, descriptor), ()):
            placed = smap.place(line) if smap.ranges else (1, line)
            if placed is None: opaque = True; continue
            by_file.setdefault(placed[0], []).append(placed[1])
        if not by_file: continue     # no line table: an abstract or synthetic method
        for file_id, lines in by_file.items():
            if file_id == 1: paths = own
            else:
                inlined = smap.files.get(file_id)
                paths = sources.find(*inlined[::-1]) if inlined else []
                if inlined and len(paths) > 1: opaque = True; paths = []
            label = f"{shown}.{method}{descriptor}" + ("" if file_id == 1 else f" (inlined from file {file_id})")
            entries += [[path, label, min(lines), max(lines)] for path in paths[:1]]
    return entries, opaque


def classfile_folders(root, android):
    """The folders of the app's compiled classes for android's module and variant, those that exist, in the checkout."""
    variant = android["variant"]
    capital = variant[:1].upper() + variant[1:]
    base = Path(root) / android["directory"] / android["module"].replace(":", "/") / "build"
    candidates = [base / "tmp/kotlin-classes" / variant, base / "intermediates/javac" / variant / "classes",
                  base / "intermediates/javac" / variant / f"compile{capital}JavaWithJavac/classes",
                  base / "intermediates/built_in_kotlinc" / variant / f"compile{capital}Kotlin/classes"]
    return [path for path in candidates if path.is_dir()]


def build_map(manifest, folder, root, listing=None):
    """{test class: {"functions", "files", "opaque"}} from a recording folder's manifest (see emulator_tests)."""
    root = Path(root)
    classes = {}
    cli = jacoco_cli()
    sources = Sources(root, listing)
    folders = [Path(path) for path in manifest["classfiles"]]
    if not folders: raise ValueError("the recording names no folder of compiled classes")
    parsed = {}
    for test, execution in manifest["classes"].items():
        entry = classes[test] = {"functions": [], "files": [], "opaque": False}
        name = test.replace(".", "/")
        for suffix in SOURCES:    # the test's own source, which a change to selects the class
            entry["files"] += sources.find(name.rpartition("/")[0], name.rpartition("/")[2] + suffix)[:1]
        if not execution or not (Path(folder) / execution).is_file():
            entry["opaque"] = True
            continue
        destination = Path(folder) / (execution + ".xml")
        try:
            report(cli, Path(folder) / execution, folders, destination)
            found = covered(destination)
        except (ValueError, ET.ParseError, subprocess.SubprocessError):
            entry["opaque"] = True
            continue
        if not found:
            entry["opaque"] = True
            continue
        seen = set()
        for each, value in found.items():
            if each not in parsed:
                parsed[each] = None
                for directory in folders:
                    try:
                        if directory.is_file():
                            with zipfile.ZipFile(directory) as archive:
                                data = archive.read(each + ".class")
                        else:
                            data = (directory / (each + ".class")).read_bytes()
                    except (FileNotFoundError, KeyError):
                        continue
                    except (OSError, zipfile.BadZipFile):
                        break
                    try: parsed[each] = parse_class(data)
                    except Unreadable: pass
                    break
            if parsed[each] is None:
                entry["opaque"] = True
                continue
            try: entries, opaque = functions(each, value, parsed[each], sources)
            except Unreadable: entries, opaque = [], True
            entry["opaque"] = entry["opaque"] or opaque
            for item in entries:
                if tuple(item) not in seen:
                    seen.add(tuple(item))
                    entry["functions"].append(item)
    return classes

# What the build or a test reads whole, which no function range places: Gradle's files and version catalog, the
# manifest, resources and assets, ProGuard rules, and the input of generated code.
WHOLE_NAMES = {"AndroidManifest.xml", "gradle.properties", "local.properties", "libs.versions.toml", "gradlew",
               "proguard-rules.pro", "consumer-rules.pro"}
WHOLE_SUFFIXES = (".gradle", ".gradle.kts", ".pro", ".proto", ".aidl", ".rs", ".toml")
WHOLE_FOLDERS = {"res", "assets", "schemas", "raw", "jniLibs", "resources"}


def runs_whole(path):
    """Whether a change to path (relative to the checkout) can change the build or what a test reads, which no function
    range places. The map's own rule would run the whole lane for most of these too, as no class entered them; this
    names them so that a class which happens to read one cannot narrow the lane."""
    parts = path.split("/")
    return parts[-1] in WHOLE_NAMES or parts[-1].endswith(WHOLE_SUFFIXES) or any(part in WHOLE_FOLDERS for part in parts[:-1]) \
        or parts[:2] == ["gradle", "wrapper"]


class Recorder(plugins.Recorder):
    """The recorder of a lane running Android instrumentation or Gradle JVM tests."""

    def records(self, lane):
        from queuekeeper import config
        command = lane.get("command") if isinstance(lane, dict) else None
        if config.queuekeeper_at(command, "android", "gradle-tests") is not None:
            unsupported = {"--record-coverage", "--skip-class"}
        elif config.queuekeeper_at(command, "android", "emulator-tests") is not None:
            unsupported = {"--record-coverage", "--skip-class", "--class", "--repeat", "--shards"}
        else:
            return False
        return not any(word.partition("=")[0] in unsupported for word in command)

    def arguments(self, lane, results):
        return ["--record-coverage", str(Path(results) / FOLDER)]

    def read(self, lane, results):
        folder = Path(results) / FOLDER
        try: manifest = json.loads((folder / MANIFEST).read_text())
        except OSError: return None
        except ValueError as error: raise ValueError(f"{folder / MANIFEST} is not JSON: {error}") from None
        if not isinstance(manifest, dict) or not isinstance(manifest.get("classes"), dict) \
                or not isinstance(manifest.get("classfiles"), list) or not isinstance(manifest.get("root"), str):
            raise ValueError(f"{folder / MANIFEST} is not a recording of classes")
        return build_map(manifest, folder, manifest["root"])

    def runs_whole(self, path):
        return runs_whole(path)

    def selection(self, lane, run, skip):
        return [word for name in skip for word in ("--skip-class", name)]


def register():
    if not any(isinstance(each, Recorder) for each in plugins.TEST_RECORDERS): plugins.TEST_RECORDERS.append(Recorder())
