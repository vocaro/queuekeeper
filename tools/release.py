#!/usr/bin/env python3
"""Cut a Queuekeeper release in two steps, and offer it in the Homebrew tap (vocaro/queuekeeper#348, #679; the developer
guide's "Cutting a release").

    python3 tools/release.py check                 list the version references and unlisted modules; exit 1 on any problem
    python3 tools/release.py bump X.Y.Z            rewrite the references and cut the changelog on release-X.Y.Z
    python3 tools/release.py publish X.Y.Z         draft the notes and print the tag and release commands
    python3 tools/release.py publish X.Y.Z --yes   ... and run them if `try` passes, then update the Homebrew tap
    python3 tools/release.py try [COMMIT]          install and test a commit with Homebrew here, publishing nothing
    python3 tools/release.py tap X.Y.Z             update the Homebrew tap alone, when publish could not
    python3 tools/release.py formula X.Y.Z         print the Homebrew formula that installs the published release

`bump` refuses a tree with any change or untracked file, a HEAD other than origin/main once origin is fetched, and a
version no greater than the current one.
It also requires changes under Unreleased in CHANGELOG.md, and refuses a module inventory
(tests/architecture/module_names.json) that holds a name the tree does not. In one commit on a new branch it moves the
changelog's entries to a dated release section and lists each module the inventory lacks. It prints the names it listed,
any name the previous release had that is gone, and the `qk land` command that lands the branch;
it does not land by itself. `publish` runs only after that landing: it refuses unless every reference at origin/main
reads X.Y.Z, the changelog on origin/main has a nonempty section for that version, and tag vX.Y.Z does not exist.
It drafts the release notes from that section, the install section of
v3.0.0's notes with the new tag and the subjects of the commits since the previous tag other than the release's own bump
commit, to --notes (by default a file in the temporary folder), and keeps a notes file that is already there, so that an
edit made after a dry run is what --yes publishes. When those notes would be longer than GitHub takes, the draft holds
only what the section says before its first `###` heading, the install section and a link to the changelog at the tag.
It refuses notes longer than GitHub takes, drafted or written by hand, with or without --yes
(vocaro/queuekeeper#738). Without --yes it runs nothing and prints the commands it would run;
with --yes it refuses notes that still hold the placeholder summary (vocaro/queuekeeper#354), and refuses, before it
tags anything, when it cannot read the Homebrew tap, the repository homebrew-tap beside this one's origin, or when
`try` fails.

`try` installs a commit, by default origin/main, on this Mac as its release would be: from an archive and a formula made
here, in a tap that only this Mac has. It runs the formula's test, `brew style` and `brew audit --strict`, and removes it
all again. An installed queuekeeper is left alone. It needs no release, so it can be run at any time.

`tap` is the last thing `publish --yes` does, since only a published release has the archive whose checksum a formula
names. It downloads the tag's source archive from GitHub, fills in packaging/homebrew/queuekeeper.rb with its address and
checksum, and commits and pushes the result to the tap from a temporary clone. Run it by itself when the release was
published and the tap was not updated. It changes nothing when the tap already offers the release, and refuses one older
than the tap offers. `formula` prints the same formula, or writes it to --output, and changes no repository. Both refuse
an archive of another version, and one of a release that needs a Git checkout to run. With --archive FILE `formula` uses
that archive, and the formula installs from it: a way to try a formula before there is a release.

The references are the `version` fields of the core's pyproject.toml and of each plugins/*/pyproject.toml
(vocaro/queuekeeper#350), and every dependency there on one of this repository's packages, which is an exact pin such as
`queuekeeper==2.0.0` wherever it is listed: dependencies, optional dependencies or build requirements. The packages are
released together and import each other's internals, so pip must refuse a set of two releases
(vocaro/queuekeeper#646). `queuekeeper.__version__` and the MCP server read the core's field rather than storing a copy.
tests/core/test_release.py fails when the references disagree, when a plugin appears that this script would not rewrite,
when a package here depends on another by anything but an exact pin, or when Python source stores a version constant
(`__version__ = "..."` or `VERSION = "..."`).
"""
import argparse
from datetime import UTC, datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import module_inventory  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CORE = "pyproject.toml"
CHANGELOG = "CHANGELOG.md"
# Python sources searched for a stored version constant, which would be one more reference to rewrite.
SOURCES = ("src/python", "plugins")
CONSTANT = re.compile(r"""^(__version__|VERSION)\s*=\s*["']""", re.M)
# A requirement on one of this repository's packages, and the one form of it: an exact pin, with extras or a marker.
DEPENDENCY = re.compile(r"\s*(queuekeeper(?:[-_.][A-Za-z0-9_.-]*)?)(?![A-Za-z0-9])(.*)", re.I | re.S)
PIN = re.compile(r"\s*(?:\[[^\]]*\]\s*)?==\s*(\d+\.\d+\.\d+)\s*(?:;.*)?", re.S)
VERSION = re.compile(r"\d+\.\d+\.\d+")
TEMPLATE = "v3.0.0"  # The release whose notes hold the install section every release repeats.
ISSUE = 348
LAND = "python3 scripts/qk land --wait --json"
BUMP = "Release Queuekeeper {version}"  # The subject of the commit bump makes, which the drafted notes leave out.
FORMULA = "packaging/homebrew/queuekeeper.rb"  # The formula's template, with @URL@ and @SHA256@ to fill in.
# The most characters GitHub takes in a release's notes. Its documentation gives no limit; its API refuses more with
# "body is too long (maximum is 125000 characters)", counting code points, as other projects report (cli/cli#7705,
# Replikanti/boneli#448).
NOTES_LIMIT = 125_000
CHANGELOG_AT = "https://github.com/vocaro/queuekeeper/blob/{tag}/" + CHANGELOG
ARCHIVE = "https://github.com/vocaro/queuekeeper/archive/refs/tags/v{version}.tar.gz"
TAP = "vocaro/homebrew-tap"  # What `brew install vocaro/tap/queuekeeper` installs from.
TAP_FORMULA = "Formula/queuekeeper.rb"
TRIAL_TAP = "queuekeeper/release-check"  # A tap on this Mac alone, there only while a formula is tried.
TRIAL = "queuekeeper-release-check"  # The formula's name there, so that an installed queuekeeper is left alone.
PACKAGED = "src/python/queuekeeper/packaged.py"  # What a release needs to run from a package manager's folder.
# Drafts kept from older versions of the tool may still contain this marker.
PLACEHOLDER = "(Summary to write before `publish --yes`"


class Refused(Exception):
    """A reason the step cannot go on, said as a sentence."""


class Reference:
    """One place a version is written: its file, line, what it is, the version it reads and the span holding it."""

    def __init__(self, path, line, label, value, start, end):
        self.path, self.line, self.label, self.value, self.start, self.end = path, line, label, value, start, end

    def __repr__(self):
        return f"{self.path}:{self.line}: {self.label} = {self.value}"


class WorkingTree:
    """The files of a checkout as they are on disk."""

    def __init__(self, root):
        self.root = Path(root)

    def read(self, path):
        file = self.root / path
        return file.read_text() if file.is_file() else None

    def plugins(self):
        folder = self.root / "plugins"
        return sorted(p.name for p in folder.iterdir() if p.is_dir() and not p.name.startswith(".")) if folder.is_dir() else []

    def python(self):
        found = []
        for base in SOURCES:
            for path in (self.root / base).rglob("*.py"):
                parts = path.relative_to(self.root).parts
                if not any(part.startswith(".") or part in ("__pycache__", "build", "node_modules") for part in parts):
                    found.append("/".join(parts))
        return sorted(found)


class Revision:
    """The files of a checkout as one commit holds them."""

    def __init__(self, root, revision):
        self.root, self.revision = Path(root), revision
        self.paths = git(root, "ls-tree", "-r", "--name-only", revision).splitlines()

    def read(self, path):
        if path not in self.paths: return None
        return git(self.root, "show", f"{self.revision}:{path}", strip=False)

    def plugins(self):
        return sorted({p.split("/")[1] for p in self.paths if p.startswith("plugins/") and p.count("/") >= 2})

    def python(self):
        return sorted(p for p in self.paths if p.endswith(".py") and p.startswith(tuple(f"{b}/" for b in SOURCES)))


def git(root, *words, strip=True):
    done = subprocess.run(["git", *words], cwd=root, capture_output=True, text=True)
    if done.returncode:
        raise Refused(f"git {' '.join(words)} failed: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip() if strip else done.stdout


def parse(version):
    """X.Y.Z as a tuple of numbers, or a refusal."""
    if not VERSION.fullmatch(version or ""):
        raise Refused(f"{version!r} is not a version of the form X.Y.Z")
    return tuple(int(part) for part in version.split("."))


def at(text, offset):
    return text.count("\n", 0, offset) + 1


def canonical(name):
    """A distribution's name as pip compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def requirements(data):
    """Every requirement a parsed pyproject.toml lists: what it depends on, optionally or not, and builds with."""
    project = data.get("project", {})
    lists = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
             data.get("build-system", {}).get("requires", [])]
    return [entry for entries in lists for entry in entries]


def pins(path, text, data, problems):
    """A version reference for each requirement on a queuekeeper package in one pyproject.toml, and the name each
    names, as (reference, name); one that is not an exact pin, or whose text cannot be found, goes to problems."""
    for key in ("dependencies", "optional-dependencies"):
        if key in data.get("project", {}).get("dynamic", []):
            problems.append(f"{path}: {key} is dynamic, so a release cannot rewrite the pins in it")
    entries = [entry for entry in requirements(data) if DEPENDENCY.fullmatch(entry)]
    found = []
    for entry in dict.fromkeys(entries):
        name, rest = DEPENDENCY.fullmatch(entry).groups()
        name, pin = canonical(name), PIN.fullmatch(rest)
        spans = [match.start(2) for match in re.finditer(rf"""(["'])({re.escape(entry)})\1""", text)]
        line = at(text, spans[0]) if spans else "?"
        if pin is None:
            core = data.get("project", {}).get("version", "X.Y.Z")
            problems.append(f"{path}:{line}: {entry!r} is not an exact pin; write it as {name}=={core}, which a release "
                            "rewrites")
            found.append((None, name, line))
        elif len(spans) != entries.count(entry):
            problems.append(f"{path}: cannot locate {entry!r} to rewrite; write it once, as a plain quoted string, for "
                            "each list that holds it")
        else:
            for span in spans:
                start = span + len(entry) - len(rest) + pin.start(1)
                reference = Reference(path, at(text, start), f"pin {name}", pin.group(1), start, start + len(pin.group(1)))
                found.append((reference, name, reference.line))
    return found


def pyproject(path, text, problems, named):
    """The version references in one pyproject.toml, checked against what tomllib reads there: its version field and
    its pins on queuekeeper packages. Each package it requires goes to named as (path, line, name)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        problems.append(f"{path} does not parse: {error}")
        return []
    project = data.get("project", {})
    found = []
    version = re.search(r'^version\s*=\s*"([^"]*)"', text, re.M)
    if "version" not in project or version is None:
        problems.append(f"{path} has no project version")
    elif version.group(1) != project["version"]:
        problems.append(f"{path}: the version line does not hold the project version {project['version']}")
    else:
        found.append(Reference(path, at(text, version.start(1)), "version", version.group(1), version.start(1), version.end(1)))
    for reference, name, line in pins(path, text, data, problems):
        named.append((path, line, name))
        if reference: found.append(reference)
    core = (DEPENDENCY.fullmatch(entry) for entry in project.get("dependencies", []))
    if path != CORE and not any(match and canonical(match.group(1)) == "queuekeeper" for match in core):
        problems.append(f"{path} does not depend on the core (queuekeeper)")
    return found


def survey(tree):
    """Every version reference in tree, and each problem that keeps them from being one release: a disagreement, a
    plugin with no version to rewrite, a dependency between the packages here that is not an exact pin, or a stored
    version constant."""
    problems, found, named = [], [], []
    text = tree.read(CORE)
    if text is None: problems.append(f"{CORE} is missing")
    else: found += pyproject(CORE, text, problems, named)
    names = {"queuekeeper"}
    for plugin in tree.plugins():
        path = f"plugins/{plugin}/pyproject.toml"
        text = tree.read(path)
        if text is None:
            problems.append(f"plugins/{plugin} has no pyproject.toml, so its version is not covered")
            continue
        found += pyproject(path, text, problems, named)
        try: names.add(canonical(tomllib.loads(text).get("project", {}).get("name", "")))
        except tomllib.TOMLDecodeError: pass
    core = next((r.value for r in found if r.path == CORE and r.label == "version"), None)
    for path, line, name in named:
        if name not in names:
            problems.append(f"{path}:{line}: depends on {name}, which is no package here")
    for path in tree.python():
        text = tree.read(path) or ""
        for match in CONSTANT.finditer(text):
            problems.append(f"{path}:{at(text, match.start())}: {match.group(1)} stores a version that a release would "
                            "have to rewrite; read queuekeeper.__version__, which the core's pyproject.toml gives")
    for reference in found:
        if core is not None and reference.value != core:
            problems.append(f"{reference.path}:{reference.line}: {reference.label} reads {reference.value}, not {core}")
    return found, problems


def current(tree):
    """The one version every reference agrees on, or a refusal naming each problem."""
    found, problems = survey(tree)
    if problems:
        raise Refused("the version references disagree:\n" + "\n".join(f"  {p}" for p in problems))
    return found[0].value, found


def inventory(tree):
    """The modules tree holds and its parsed inventory of module names."""
    workspace, names = tree.read(module_inventory.WORKSPACE), tree.read(module_inventory.NAMES)
    for path, text in ((module_inventory.WORKSPACE, workspace), (module_inventory.NAMES, names)):
        if text is None: raise Refused(f"{path} is missing")
    return module_inventory.modules(tree.python(), json.loads(workspace)), json.loads(names)


def previous_tag(root, revision):
    """The latest release tag revision descends from, or None."""
    done = subprocess.run(["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", revision], cwd=root,
                          capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def dropped_since(root, tag, present, names):
    """The names the release tagged tag held, as modules or in its inventory, that are neither here now nor kept by
    today's inventory, so that no other check speaks of them."""
    tree = Revision(root, tag)
    workspace, listed = tree.read(module_inventory.WORKSPACE), tree.read(module_inventory.NAMES)
    released = set() if workspace is None else module_inventory.modules(tree.python(), json.loads(workspace))
    if listed is not None:
        held = json.loads(listed)
        # Up to 2.0.0 the inventory also held old names that led to moved modules.
        released |= set(held["modules"]) | set(held.get("forwarded", {}))
    return sorted(released - present - set(names["modules"]))


def rewrite(root, references, version):
    """Write version over each reference's span, from the end of each file backward."""
    files = {}
    for reference in references: files.setdefault(reference.path, []).append(reference)
    for path, spans in files.items():
        file = Path(root) / path
        text = file.read_text()
        for reference in sorted(spans, key=lambda r: r.start, reverse=True):
            text = text[:reference.start] + version + text[reference.end:]
        file.write_text(text)


def changelog_section(text, name):
    """Find one second-level release heading, optionally followed by its date, and the end of its section."""
    heading = re.compile(rf"^## {re.escape(name)}(?: - [0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})?[ \t]*$", re.M)
    matches = list(heading.finditer(text))
    if len(matches) > 1:
        raise Refused(f"{CHANGELOG} has more than one {name} section")
    if not matches:
        return None
    match = matches[0]
    following = re.compile(r"^#{1,2} ", re.M).search(text, match.end())
    return match, following.start() if following else len(text)


def require_changelog_section(text, name):
    section = changelog_section(text, name)
    if section is None:
        raise Refused(f"{CHANGELOG} has no {name} section")
    heading, end = section
    body = text[heading.end():end].strip()
    visible = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    if not re.sub(r"^#{3,6} .*$", "", visible, flags=re.M).strip():
        raise Refused(f"the {name} section of {CHANGELOG} is empty")
    return heading, body


def bump(root, version, out=sys.stdout):
    wanted = parse(version)
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise Refused("the tree has changes or untracked files; bump from a clean checkout of origin/main")
    git(root, "fetch", "-q", "origin", "main")
    head, main = git(root, "rev-parse", "HEAD"), git(root, "rev-parse", "origin/main")
    if head != main:
        raise Refused(f"HEAD ({head[:12]}) is not origin/main ({main[:12]}); bump from current main")
    old, references = current(WorkingTree(root))
    if wanted <= parse(old):
        raise Refused(f"{version} is not greater than the current version {old}")
    present, names = inventory(WorkingTree(root))
    gone = module_inventory.differences(present, names["modules"])
    if gone:
        raise Refused(f"{module_inventory.NAMES} holds names the tree does not:\n"
                      + "\n".join(f"  {line}" for line in gone))
    added = module_inventory.unlisted(present, names)
    previous = previous_tag(root, "HEAD")
    dropped = dropped_since(root, previous, present, names) if previous else []
    branch = f"release-{version}"
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], cwd=root,
                      capture_output=True).returncode == 0:
        raise Refused(f"branch {branch} already exists")
    changelog = WorkingTree(root).read(CHANGELOG) or ""
    heading, _ = require_changelog_section(changelog, "Unreleased")
    if changelog_section(changelog, version):
        raise Refused(f"{CHANGELOG} already has a {version} section")
    date = datetime.now(UTC).date()
    changelog = changelog[:heading.start()] + f"## Unreleased\n\n## {version} - {date}" + changelog[heading.end():]
    git(root, "switch", "-q", "-c", branch)
    (Path(root) / CHANGELOG).write_text(changelog)
    rewrite(root, references, version)
    if added: (Path(root) / module_inventory.NAMES).write_text(module_inventory.listing(names, added))
    now, _ = current(WorkingTree(root))
    assert now == version, now
    git(root, "commit", "-q", "-a", "-m", f"{BUMP.format(version=version)}\n\nRefs #{ISSUE}")
    print(f"Rewrote {len(references)} version references from {old} to {version} and updated the changelog on {branch}.", file=out)
    if added:
        print(f"Listed {len(added)} new module names in {module_inventory.NAMES}, which releases them:", file=out)
        for name in added: print(f"  {name}", file=out)
    if dropped:
        print(f"Released in {previous}, and now gone. Before landing, see that "
              f"{CHANGELOG} says of each what to use instead ({module_inventory.GUIDE}):",
              file=out)
        for name in dropped: print(f"  {name}", file=out)
    print(f"Land it through the queue, then run `python3 tools/release.py publish {version}`:\n\n  {LAND}", file=out)


def install_section(body, tag):
    """The install section of the template release's notes, naming tag instead."""
    match = re.search(r"^(#+) Install\b", body, re.M)
    if match is None:
        raise Refused(f"{TEMPLATE}'s release notes have no Install section")
    level = len(match.group(1))
    end = re.compile(rf"^#{{1,{level}}} ", re.M).search(body, match.end(1))
    return body[match.start():end.start() if end else len(body)].strip().replace(TEMPLATE, tag)


def demote_headings(text):
    """Text with each heading one level deeper (at most six), leaving fenced code untouched."""
    lines, fence = [], None
    for line in text.split("\n"):
        opening = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if fence:
            if opening and opening.group(1)[0] == fence[0] and len(opening.group(1)) >= len(fence) \
                    and not line.strip().strip(fence[0]):
                fence = None
        elif opening:
            fence = opening.group(1)
        elif re.match(r"#{1,5} ", line):
            line = "#" + line
        lines.append(line)
    return "\n".join(lines)


def notes(root, version, previous, main, summary):
    """The drafted notes: the changelog summary, the install section, and the subject of each commit since previous
    other than the release's own bump. When GitHub would refuse those as too long, the short notes instead."""
    tag = f"v{version}"
    done = subprocess.run(["gh", "release", "view", TEMPLATE, "--json", "body", "--jq", ".body"], cwd=root,
                          capture_output=True, text=True)
    if done.returncode:
        raise Refused(f"gh release view {TEMPLATE} failed: {done.stderr.strip()}")
    span = f"{previous}..{main}" if previous else main
    bump = BUMP.format(version=version)
    subjects = [s for s in git(root, "log", "--no-merges", "--format=%s", span).splitlines() if s != bump]
    since = f"since {previous}" if previous else "in this release"
    changes = "\n".join(f"- {subject}" for subject in subjects) or "- (none)"
    install = demote_headings(install_section(done.stdout, tag))
    full = f"### Summary\n\n{demote_headings(summary)}\n\n{install}\n\n### Commits {since}\n\n{changes}\n"
    return full if len(full) <= NOTES_LIMIT else short_notes(version, summary, install)


def short_notes(version, summary, install):
    """The notes of a release whose changelog section is too long for them: what the section says before its first
    heading, the install section, and a link to the changelog at the tag."""
    opening = re.split(r"^### ", summary, maxsplit=1, flags=re.M)[0].strip()
    if not opening:
        raise Refused(f"the {version} section of {CHANGELOG} is too long for GitHub's release notes and has no summary "
                      "before its first ### heading to use instead; write the notes in a file and pass it with --notes")
    changelog = CHANGELOG_AT.format(tag=f"v{version}")
    opening = opening.replace("](#", f"]({changelog}#")  # The headings it links to stay in the changelog.
    return (f"{opening}\n\n{install}\n\n### Full changelog\n\n"
            f"Every change is listed in [the changelog]({changelog}).\n")


def publish(root, version, yes=False, notes_path=None, out=sys.stdout):
    parse(version)
    tag = f"v{version}"
    git(root, "fetch", "-q", "--tags", "origin", "main")
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=root,
                      capture_output=True).returncode == 0:
        raise Refused(f"tag {tag} already exists")
    main = git(root, "rev-parse", "origin/main")
    tree = Revision(root, main)
    found, problems = survey(tree)
    wrong = problems + [f"{r!r}, not {version}" for r in found if r.value != version]
    if wrong:
        raise Refused(f"origin/main ({main[:12]}) does not hold the bump to {version}; land "
                      f"`python3 tools/release.py bump {version}` first:\n" + "\n".join(f"  {w}" for w in wrong))
    _, summary = require_changelog_section(tree.read(CHANGELOG) or "", version)
    previous = previous_tag(root, main)
    path = Path(notes_path) if notes_path else Path(tempfile.gettempdir()) / f"queuekeeper-{tag}-notes.md"
    if path.exists():
        print(f"Keeping the release notes already at {path}; delete it to draft them again.", file=out)
    else:
        path.write_text(notes(root, version, previous, main, summary))
        print(f"Drafted the release notes at {path}.", file=out)
    text = path.read_text(newline="")  # As GitHub gets it, each character of a line ending counted.
    if len(text) > NOTES_LIMIT:
        raise Refused(f"nothing is published: the release notes at {path} have {len(text):,} characters, and GitHub "
                      f"takes at most {NOTES_LIMIT:,}; pass a shorter file with --notes")
    unwritten = PLACEHOLDER in text
    if unwritten and yes:
        raise Refused(f"the release notes at {path} still hold the placeholder summary; delete the draft "
                      f"to regenerate it from {CHANGELOG} and run this step again")
    address = tap_address(root)
    unread = tap_unread(address)
    if unread and yes: raise Refused(f"nothing is published: {unread}")
    commands = [["git", "tag", "-a", tag, "-m", f"Queuekeeper {version}", main],
                ["git", "push", "origin", tag],
                ["gh", "release", "create", tag, "--verify-tag", "--title", f"Queuekeeper {version}",
                 "--notes-file", str(path)]]
    print(("Running:" if yes else "Dry run; with --yes these run:"), file=out)
    for command in commands:
        print(f"  {shlex.join(command)}", file=out)
    print(f"Before them, Homebrew installs and tests {version} on this Mac, and nothing is published if that fails.\n"
          f"After them, the Homebrew tap at {address} is updated to {version}.", file=out)
    if not yes:
        if unread: print(f"Before --yes: {unread}", file=out)
        if unwritten:
            print(f"Before --yes, delete the old draft at {path} to regenerate it from {CHANGELOG}.", file=out)
        return
    try: try_formula(root, main, out)
    except Refused as refusal:
        raise Refused(f"nothing is published, since trying {version} with Homebrew failed: {refusal}") from refusal
    for command in commands:
        out.flush()
        if subprocess.run(command, cwd=root).returncode:
            raise Refused(f"{shlex.join(command)} failed; the steps before it are done")
    print(f"Published {tag} at {main[:12]}.", file=out)
    try: tap(root, version, out)
    except Refused as refusal:
        raise Refused(f"{tag} is published, but the Homebrew tap does not offer it yet: {refusal}\n"
                      f"Finish with `python3 tools/release.py tap {version}`.") from refusal


def download(url):
    """The bytes at url, or a refusal."""
    try:
        with urllib.request.urlopen(url, timeout=60) as response: return response.read()
    except (urllib.error.URLError, OSError) as error:
        raise Refused(f"cannot download {url}: {error}") from error


def archived(data, path):
    """The text of one file in a source archive, below the folder that holds everything in it, or None."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive:
            if member.isfile() and member.name.partition("/")[2] == path:
                return archive.extractfile(member).read().decode()
    return None


def rendered(root, version, archive=None, template=None):
    """The formula that installs a release from its published archive, or from the local one given.
    The template is this checkout's unless given."""
    parse(version)
    url = Path(archive).resolve().as_uri() if archive else ARCHIVE.format(version=version)
    try:
        data = Path(archive).read_bytes() if archive else download(url)
        core, packaged = archived(data, CORE), archived(data, PACKAGED)
        held = tomllib.loads(core or "").get("project", {}).get("version")
    except (OSError, tarfile.TarError, ValueError) as error:
        raise Refused(f"cannot read the archive at {url}: {error}") from error
    if held != version: raise Refused(f"the archive at {url} holds version {held}, not {version}")
    if packaged is None:
        raise Refused(f"Queuekeeper {version} runs only from a Git checkout, so no formula can install it; "
                      f"use a release that has {PACKAGED}")
    text = template or (Path(root) / FORMULA).read_text()
    for name, value in (("@URL@", url), ("@SHA256@", hashlib.sha256(data).hexdigest())):
        if text.count(name) != 1: raise Refused(f"{FORMULA} does not hold {name} once")
        text = text.replace(name, value)
    # The comment about the template is for this repository.
    return text[:text.index("#\n# This is a template.")] + text[text.index("class Queuekeeper"):]


def formula(root, version, archive=None, output=None, out=sys.stdout):
    text = rendered(root, version, archive)
    if output:
        Path(output).write_text(text)
        print(f"Wrote the formula of {version} to {output}.", file=out)
    else:
        print(text, end="", file=out)


class Homebrew:
    """This Mac's Homebrew, kept from updating, upgrading or cleaning up anything else. Its logs and its list of trusted
    taps go in folder, so that the account's own stay as they are."""

    def __init__(self, folder):
        self.env = {**os.environ, "HOMEBREW_LOGS": f"{folder}/logs", "XDG_CONFIG_HOME": str(folder),
                    **{f"HOMEBREW_NO_{name}": "1" for name in (
                        "ANALYTICS", "ASK", "AUTO_UPDATE", "ENV_HINTS", "INSTALL_CLEANUP", "INSTALL_UPGRADE",
                        "INSTALLED_DEPENDENTS_CHECK")}}

    def status(self, *words):
        """A command's exit status and everything it printed."""
        try:
            done = subprocess.run(["brew", *words], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace", env=self.env)
        except OSError as error:
            raise Refused(f"cannot run Homebrew, which tries a release before it is published: {error}") from error
        return done.returncode, done.stdout.strip()

    def run(self, *words):
        status, output = self.status(*words)
        if status: raise Refused(f"`{shlex.join(['brew', *words])}` failed (exit {status}):\n{output}")
        return output

    def remove_trial(self):
        """Remove what a try, this one or an interrupted one, left on this Mac."""
        if self.status("list", "--versions", TRIAL)[0] == 0: self.run("uninstall", "--force", TRIAL)
        if TRIAL_TAP in self.run("tap").split(): self.run("untap", "--force", TRIAL_TAP)
        for link in Path(self.run("--cache")).glob(f"{TRIAL}--*"):
            link.resolve().unlink(missing_ok=True)
            link.unlink(missing_ok=True)


def try_formula(root, revision="origin/main", out=sys.stdout):
    """Install a commit on this Mac with Homebrew as its release would be, test it and remove it again, or refuse.

    Nothing leaves this Mac: the archive is made here, and the formula is in a tap that only this Mac has."""
    commit = git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    tree = Revision(root, commit)
    version = tomllib.loads(tree.read(CORE) or "").get("project", {}).get("version")
    parse(version)
    name = f"{TRIAL_TAP}/{TRIAL}"
    print(f"Trying {version} ({commit[:12]}) with Homebrew on this Mac. Nothing is published by this.", file=out)
    out.flush()
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / f"queuekeeper-{version}.tar.gz"
        git(root, "archive", "--format=tar.gz", f"--prefix=queuekeeper-{version}/", "-o", str(archive), commit)
        text = rendered(root, version, archive, tree.read(FORMULA))
        homebrew = Homebrew(folder)
        developer = "is enabled" in homebrew.run("developer")
        try:
            homebrew.remove_trial()
            homebrew.run("tap-new", "--no-git", TRIAL_TAP)
            file = Path(homebrew.run("--repository", TRIAL_TAP)) / f"Formula/{TRIAL}.rb"
            file.write_text(text.replace("class Queuekeeper <", "class QueuekeeperReleaseCheck <"))
            # The install comes first and without `brew trust`, as for someone who runs the command the guide gives.
            for words in (("install", "--build-from-source", "--skip-link", name), ("trust", "--formula", name),
                          ("test", "--force", name), ("style", name), ("audit", "--strict", name)):
                homebrew.run(*words)
                if words[0] != "trust": print(f"  brew {words[0]}: passed", file=out)
                out.flush()
        finally:
            try: homebrew.remove_trial()
            except Refused as left: print(f"The try is still on this Mac: {left}", file=out)
            # Commands such as `brew test` turn it on, and `brew update` then follows unreleased versions.
            if not developer: homebrew.status("developer", "off")
    print(f"Homebrew installs and runs {version}.", file=out)


def tap_address(root):
    """The tap's address: the repository beside this one's origin, reached as the release's tag is pushed."""
    origin = git(root, "remote", "get-url", "origin").rstrip("/")
    return f"{origin[:origin.rfind('/')]}/{TAP.partition('/')[2]}.git"


def tap_unread(address):
    """Why the tap cannot be read and what to do about it, or None when it can."""
    done = subprocess.run(["git", "ls-remote", "-q", address], capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if done.returncode == 0: return None
    return (f"cannot read the Homebrew tap at {address}: {' '.join(done.stderr.split())}\nIf it does not exist yet, the "
            f"owner creates it, once, with `gh repo create {TAP} --public`. It may stay empty.")


def tap(root, version, out=sys.stdout):
    """Commit the formula of a published release to the tap and push it, from a temporary clone."""
    parse(version)
    address = tap_address(root)
    unread = tap_unread(address)
    if unread: raise Refused(unread)
    text = rendered(root, version)
    # The clone has none of this repository's own configuration, which may hold who commits here.
    identity = [word for key in ("user.name", "user.email") if (value := git(root, "config", "--default", "", "--get", key))
                for word in ("-c", f"{key}={value}")]
    with tempfile.TemporaryDirectory() as folder:
        clone = Path(folder) / "tap"
        git(folder, "clone", "-q", "--depth", "1", address, str(clone))
        file = clone / TAP_FORMULA
        held = re.search(r"/v(\d+\.\d+\.\d+)\.tar\.gz", file.read_text()) if file.is_file() else None
        if held and parse(held.group(1)) > parse(version):
            raise Refused(f"the Homebrew tap at {address} already offers {held.group(1)}, which is newer than {version}")
        file.parent.mkdir(exist_ok=True)
        file.write_text(text)
        git(clone, "add", TAP_FORMULA)
        if not git(clone, "status", "--porcelain"):
            print(f"The Homebrew tap at {address} already offers {version}.", file=out)
            return
        git(clone, *identity, "commit", "-q", "-m", f"queuekeeper {version}")
        git(clone, "push", "-q", "origin", "HEAD")
    print(f"The Homebrew tap at {address} now offers {version}.", file=out)


def check(root, out=sys.stdout):
    found, problems = survey(WorkingTree(root))
    for reference in found: print(reference, file=out)
    tree = WorkingTree(root)
    present, names = inventory(tree)
    problems += module_inventory.differences(present, names["modules"])
    for name in module_inventory.unlisted(present, names):
        print(f"not yet in {module_inventory.NAMES}: {name} (bump lists it)", file=out)
    for problem in problems: print(f"problem: {problem}", file=out)
    if problems: raise Refused(f"{len(problems)} problems")


def main(argv=None, root=ROOT, out=sys.stdout):
    parser = argparse.ArgumentParser(prog="tools/release.py", description=__doc__.split("\n\n")[0])
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("check", help="list every version reference and each problem")
    step = steps.add_parser("bump", help="cut the changelog and commit the version references on release-X.Y.Z")
    step.add_argument("version")
    step = steps.add_parser("publish", help="tag the landed bump, create its GitHub release and update the Homebrew tap")
    step.add_argument("version")
    step.add_argument("--yes", action="store_true", help="run the commands instead of printing them")
    step.add_argument("--notes", metavar="FILE", help="the release notes: a file to publish as it is, or to draft when "
                      "it does not exist")
    step = steps.add_parser("try", help="install and test a commit on this Mac with Homebrew, publishing nothing")
    step.add_argument("revision", nargs="?", default="origin/main", help="the commit to try (default: origin/main)")
    step = steps.add_parser("tap", help="update the Homebrew tap to a published release, when publish could not")
    step.add_argument("version")
    step = steps.add_parser("formula", help="write the Homebrew formula of a published release")
    step.add_argument("version")
    step.add_argument("--output", metavar="FILE", help="the file to write; printed when absent")
    step.add_argument("--archive", metavar="FILE", help="a local source archive to install from, to try the formula")
    arguments = parser.parse_args(argv)
    try:
        if arguments.step == "check": check(root, out)
        elif arguments.step == "bump": bump(root, arguments.version, out)
        elif arguments.step == "try": try_formula(root, arguments.revision, out)
        elif arguments.step == "tap": tap(root, arguments.version, out)
        elif arguments.step == "formula": formula(root, arguments.version, arguments.archive, arguments.output, out)
        else: publish(root, arguments.version, arguments.yes, arguments.notes, out)
    except Refused as refusal:
        print(f"release.py: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
