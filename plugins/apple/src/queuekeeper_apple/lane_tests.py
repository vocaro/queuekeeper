"""The Swift tests of a project and what a lane's command selects of them, for `qk doctor`'s reading of whether every
test has a lane (queuekeeper.lane_coverage, #289), read from the source without building anything:

- swift test and qk apple xctest select their package's test targets, narrowed by --filter and --skip;
- xcodebuild test and qk apple simulator-tests, with -only-testing:Target/Class, select that class;
- swift build, swift run and an xcodebuild that tests nothing select no test.
"""
import posixpath
import re

from queuekeeper import plugins
from queuekeeper.lane_coverage import NOTHING, Selection, Test, Unread, Words, under

# What hides code from a reading of Swift's declarations, in the order the language sees it.
LITERAL = re.compile(r'""".*?"""|"(?:[^"\\\n]|\\.)*"|//[^\n]*|/\*.*?\*/', re.S)
TOKEN = re.compile(r"@Suite\b|@Test\b|\bfunc\s+(test\w*)|\b(class|struct|enum|actor|plugin|protocol)\s+([A-Za-z_][\w.]*)"
                   r"|[{}]")
CLASS = re.compile(r"\bclass\s+(\w+)\s*(?:<[^>{]*>)?\s*:\s*([^{]+)\{")
TEST_TARGET = re.compile(r"\.testTarget\s*\(")


def code_of(source, keep_strings=False):
    """Swift source with comments blanked, and string literals too unless keep_strings."""
    return LITERAL.sub(lambda match: match[0] if keep_strings and match[0].startswith('"') else " ", source)


def read_declarations(code):
    """From one file's code: the types holding a func test..., those holding a Swift Testing test or marked @Suite,
    and whether a @Test stands outside any type."""
    methods, suites, free = set(), set(), False
    stack, pending, suite_next = [], None, False
    def enclosing(): return next((name for name in reversed(stack) if name), None)
    for match in TOKEN.finditer(code):
        token = match[0]
        if token == "{":
            stack.append(pending)
            pending = None
        elif token == "}":
            if stack: stack.pop()
        elif token == "@Suite": suite_next = True
        elif token == "@Test":
            if enclosing(): suites.add(enclosing())
            else: free = True
        elif match[1]:
            if enclosing(): methods.add(enclosing())
        elif match[3] not in ("func", "var", "let"):  # `class func` declares no class
            pending = match[3]
            if suite_next: suites.add(pending)
            suite_next = False
    return methods, suites, free


def swift_tests(sources):
    """The XCTest classes, across the project's files as a class may derive from another file's, and the Swift Testing
    suites, from {path: code}. A class that declares no test of its own is a base, not a test."""
    bases, homes, methods, found = {}, {}, set(), set()
    for path, code in sources.items():
        for name, inherited in CLASS.findall(code):
            bases[name] = {re.split(r"[<\s]", base.strip())[0].split(".")[-1]
                           for base in re.split(r"\bwhere\b", inherited)[0].split(",")}
            homes[name] = path
        held, suites, free = read_declarations(code)
        methods |= held
        if re.search(r"\bimport\s+(?:\w+\s+)?Testing\b", code):
            found |= {Test("swift", path, name) for name in suites}
            if free: found.add(Test("swift", path, posixpath.splitext(posixpath.basename(path))[0]))
    derived, grew = {"XCTestCase"}, True
    while grew:
        more = {name for name, parents in bases.items() if parents & derived} - derived
        derived |= more
        grew = bool(more)
    return found | {Test("swift", homes[name], name) for name in derived & methods & set(homes)}


def test_targets(root, package):
    """{target name: its directory, from the root} for the package at root/package, as its manifest spells them."""
    try: manifest = (root / package / "Package.swift").read_text(errors="replace")
    except OSError: raise Unread(f"it tests the package at {package}, which has no readable Package.swift")
    manifest, targets = code_of(manifest, keep_strings=True), {}
    for match in TEST_TARGET.finditer(manifest):
        depth, end = 1, match.end()
        while depth and end < len(manifest):
            depth += {"(": 1, ")": -1}.get(manifest[end], 0)
            end += 1
        call = manifest[match.end():end]
        name, path = re.search(r'\bname:\s*"([^"]+)"', call), re.search(r'\bpath:\s*"([^"]+)"', call)
        if not name: raise Unread(f"a test target in {package}/Package.swift has no literal name")
        targets[name[1]] = posixpath.normpath(posixpath.join(package, path[1] if path else f"Tests/{name[1]}"))
    if not targets: raise Unread(f"{package}/Package.swift spells out no test target this can read")
    return targets


def compiled(patterns):
    try: return [re.compile(pattern) for pattern in patterns]
    except re.error as error: raise Unread(f"its filter is not a regular expression: {error}")


def swift_package(root, words):
    """swift test's or qk apple xctest's selection."""
    parser = Words()
    parser.add_argument("--package-path", action="append")
    parser.add_argument("--filter", action="append", default=[])
    parser.add_argument("--skip", action="append", default=[])
    known, _ = parser.parse_known_args(words)
    if any("/" in pattern for pattern in known.filter + known.skip):
        raise Unread("its filter or skip names a single test")
    filters, skips = compiled(known.filter), compiled(known.skip)
    targets = {}
    for package in known.package_path or ["."]:
        for target, directory in test_targets(root, posixpath.normpath(package)).items():
            targets[directory] = target
    def selects(test):
        if test.kind != "swift": return False
        for directory, target in targets.items():
            if under(test.path, directory):
                identity = f"{target}.{test.name}"
                return (not filters or any(pattern.search(identity) for pattern in filters)) \
                    and not any(pattern.search(identity) for pattern in skips)
        return False
    return Selection(selects, bool(filters))


def only_testing(words):
    """xcodebuild test's selection, where it spells one out class by class."""
    if any(word.startswith("-skip-testing") for word in words):
        raise Unread("it runs a scheme's tests less those it skips, and this does not read a test plan")
    named = [word[len("-only-testing:"):] for word in words if word.startswith("-only-testing:")]
    if not named or len(named) != sum(word.startswith("-only-testing") for word in words):
        raise Unread("it runs what its scheme's test plan holds, and this does not read a test plan")
    classes = set()
    for name in named:
        parts = name.split("/")
        if len(parts) < 2: raise Unread(f"-only-testing:{name} names a whole target, whose classes this cannot list")
        classes.add(parts[1].removesuffix("()"))
    return Selection(lambda test: test.kind == "swift" and test.name.split(".")[-1] in classes, False)


class Reader(plugins.TestReader):
    """Swift's, for plugins.TEST_READERS."""

    def source(self, path): return path.endswith(".swift")

    def holds(self, text): return bool(re.search(r"XCTestCase|@Test\b|@Suite\b", code_of(text)))

    def tests(self, sources): return swift_tests({path: code_of(text) for path, text in sources.items()})

    def selection(self, root, words):
        tool, action, rest = posixpath.basename(words[0]), "".join(words[1:2]), words[2:]
        if tool == "swift":
            return swift_package(root, rest) if action == "test" else NOTHING if action in ("build", "run") else None
        if tool == "xcodebuild":
            return only_testing(words) if {"test", "test-without-building"} & set(words) else NOTHING
        if tool != "qk" or action != "apple": return None
        action, rest = "".join(rest[:1]), rest[1:]
        if action == "xctest": return swift_package(root, rest)
        if action != "simulator-tests": return None
        if any(word.partition("=")[0] == "--device-test-arg" for word in rest):
            raise Unread("it gives a device type a selection of its own with --device-test-arg, which this does not read")
        return only_testing(rest)


READER = Reader()
