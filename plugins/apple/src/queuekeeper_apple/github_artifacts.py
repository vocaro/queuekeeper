"""Release archives of private GitHub repositories, put in SwiftPM's artifact cache before a build needs them: the
project's "githubArtifacts" (settings.github_artifacts) and `qk apple github-artifacts`.

SwiftPM downloads a binary target from its URL. For a release of a private repository GitHub answers that browser URL
with 404, even with a token, so the archive is fetched through GitHub's release API instead. SwiftPM 6.2 to 6.4 keeps
archives under artifacts/, each named by its URL with every character outside C99's identifiers replaced, and checks
the manifest's checksum before it extracts one. The same checksum is checked here before an archive enters the cache,
and for one that is there already. Nothing changes a published manifest, pin, archive or checksum, and bytes in the
cache that do not match are left as they are and refused.
"""
import argparse
import base64
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
from time import monotonic
import urllib.error
import urllib.parse
import urllib.request

from queuekeeper.config import load
from queuekeeper.processes import stoppable_sleep

ARTIFACT = re.compile(r'url:\s*"(https://github\.com/[^"\s]+/releases/download/[^"\s]+\.zip)"\s*,\s*'
                      r'checksum:\s*"([a-f0-9]{64})"')
RELEASE = re.compile(r'https://github\.com/([\w.-]+)/([\w.-]+)/releases/download/([^/]+)/([^/?#]+\.zip)')
# Seconds between the tries of a request that GitHub could not be reached for, and how long after the first try began
# the last may begin. The run holds its slot meanwhile, so this rides out a brief failure and no more. One try that
# waited out request's own 60 s still leaves time for a second.
PAUSES, RETRY_WITHIN = (2, 5, 10), 120


def token():
    """Use an explicit run token, gh's login, or the run's Git credential helper, without prompts."""
    supplied = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if supplied:
        return supplied
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    for command, data in [(["gh", "auth", "token"], None),
                          (["git", "credential", "fill"], "protocol=https\nhost=github.com\n\n")]:
        try:
            result = subprocess.run(command, input=data, capture_output=True, text=True,
                                    env=environment, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode:
            continue
        if data is None and result.stdout.strip():
            return result.stdout.strip()
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if fields.get("password"):
            return fields["password"]
    raise RuntimeError("GitHub read credentials unavailable: set GH_TOKEN, sign in with `gh auth login`, or configure "
                       "Git's credential helper for github.com")


class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" or target.username or target.password:
            raise RuntimeError("GitHub artifact redirected outside HTTPS")
        redirected = super().redirect_request(request, fp, code, message, headers, url)
        if redirected is not None and target.netloc != urllib.parse.urlsplit(request.full_url).netloc:
            redirected.remove_header("Authorization")
        return redirected


def request(path, credential, accept="application/vnd.github+json"):
    """Only API requests receive the token; cross-host redirects strip it. Errors omit signed URLs."""
    url = "https://api.github.com/" + path
    query = urllib.request.Request(url, headers={"Authorization": "Bearer " + credential,
                                                "Accept": accept, "User-Agent": "queuekeeper"})
    with connection():
        return urllib.request.build_opener(Redirect()).open(query, timeout=60)


class Unreachable(RuntimeError):
    """The connection to GitHub failed, so the same request may succeed in a moment."""


@contextlib.contextmanager
def connection():
    """Tell a connection that failed (Unreachable) from an answer that will not change by asking again.

    urllib wraps what fails while it sends a request in URLError, and lets what fails while it reads the answer or its
    body through: a timeout or a reset, both OSError as a failed name lookup is, or an answer cut short. HTTPError is
    a URLError too, but GitHub did answer. So did a server whose certificate is not trusted. Wrap only network calls
    in this: a full disk is an OSError as well. The messages name the failure's type alone, since its text may hold a
    signed URL.
    """
    try:
        yield
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"GitHub API returned HTTP {error.code}; check read access and token expiry") from None
    except (OSError, http.client.BadStatusLine, http.client.IncompleteRead) as error:
        cause = error.reason if isinstance(error, urllib.error.URLError) else error
        if isinstance(cause, ssl.SSLCertVerificationError):
            raise RuntimeError("GitHub API's certificate could not be verified; check this Mac's clock and proxy") from None
        raise Unreachable(f"GitHub API could not be reached ({type(cause).__name__})") from None


def fetch(path, credential, receive, *accept):
    """receive(response) for an API request, made again from the start when the connection fails before receive
    returns: up to len(PAUSES) times, none begun later than RETRY_WITHIN seconds after the first."""
    began = monotonic()
    for tried, pause in enumerate((*PAUSES, None), 1):
        try:
            with request(path, credential, *accept) as response:
                return receive(response)
        except Unreachable as error:
            if pause is None or monotonic() - began + pause > RETRY_WITHIN:
                raise RuntimeError(f"{error}; tries made: {tried}") from None
            print(f"queuekeeper: {error}; trying again in {pause} s", file=sys.stderr, flush=True)
        stoppable_sleep(pause, "waiting to reach GitHub again")


def api_json(path, credential):
    def body(response):
        with connection():
            return response.read()
    return json.loads(fetch(path, credential, body))


def save(response, output):
    """Write a response's body to the file output, in place of what a try before it left there."""
    output.seek(0)
    output.truncate()
    while True:
        with connection():
            chunk = response.read(1024 * 1024)
            # A read of a given size reports a body cut short as its end; length is what Content-Length still promises.
            if not chunk and getattr(response, "length", None):
                raise http.client.IncompleteRead(b"", response.length)
        if not chunk:
            return
        output.write(chunk)


def cache_directory(cache_path=None):
    if cache_path is not None:
        return Path(cache_path) / "artifacts"
    base = Path.home() / "Library/Caches" if sys.platform == "darwin" else Path.home() / ".cache"
    return base / "org.swift.swiftpm/artifacts"


def digest(path):
    hashed = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hashed.update(chunk)
    return hashed.hexdigest()


def check(path, expected):
    if path.is_symlink() or not path.is_file() or digest(path) != expected:
        raise RuntimeError(f"Artifact cache checksum mismatch at {path}; existing bytes were preserved")


def prepare_archive(url, expected, cache_path=None):
    match = RELEASE.fullmatch(url)
    if not match or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise ValueError("Expected a GitHub release zip URL and its pinned SHA-256")
    cache = cache_directory(cache_path)
    # SwiftPM's spm_mangledToC99ExtendedIdentifier, for the ASCII GitHub URLs accepted above.
    destination = cache / re.sub(r"[^a-zA-Z0-9_]", "_", url)
    if destination.exists() or destination.is_symlink():
        check(destination, expected)
        print(f"Verified cached artifact: {url}")
        return destination
    owner, repository, tag, filename = match.groups()
    credential = token()
    release = api_json(f"repos/{owner}/{repository}/releases/tags/{urllib.parse.quote(tag, safe='')}", credential)
    assets = [asset for asset in release.get("assets", []) if asset.get("name") == urllib.parse.unquote(filename)]
    if len(assets) != 1 or type(assets[0].get("id")) is not int:
        raise RuntimeError("Pinned GitHub release asset is missing or ambiguous")
    asset = assets[0]
    cache.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".github-artifact-", dir=cache)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as output:
            fetch(f"repos/{owner}/{repository}/releases/assets/{asset['id']}", credential,
                  lambda response: save(response, output), "application/octet-stream")
            output.flush()
            os.fsync(output.fileno())
        check(temporary, expected)
        try:
            os.link(temporary, destination)  # create-only: another build may have filled this cache
        except FileExistsError:
            check(destination, expected)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Downloaded and verified artifact: {url}")
    return destination


def manifest(root, package=None):
    if package is None:
        return (Path(root) / "Package.swift").read_text()
    resolved = json.loads((Path(root) / "Package.resolved").read_text())
    pins = [pin for pin in resolved["pins"] if pin["identity"].lower() == package.lower()]
    if len(pins) != 1:
        raise ValueError(f"Package.resolved must pin exactly one {package}")
    pin = pins[0]
    location = pin["location"]
    match = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?", location)
    revision = pin["state"]["revision"]
    if not match or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Expected a GitHub package pinned to a full commit")
    checkout = Path(root) / ".build/checkouts" / package
    if checkout.is_dir():
        result = subprocess.run(["git", "-C", str(checkout), "show", f"{revision}:Package.swift"],
                                capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return result.stdout
    owner, repository = match.groups()
    data = api_json(f"repos/{owner}/{repository}/contents/Package.swift?ref={revision}", token())
    if data.get("encoding") != "base64":
        raise RuntimeError("GitHub did not return the pinned package manifest")
    return base64.b64decode(data["content"]).decode("utf-8")


def prepare(root, package=None, cache_path=None):
    """Put each archive that the manifest pins in SwiftPM's cache: the manifest of the checkout at root, or of package
    at the commit the checkout's Package.resolved pins. The manifest is read as text, never run."""
    artifacts = ARTIFACT.findall(manifest(root, package))
    if not artifacts:
        raise ValueError("No literal GitHub binary artifact URL and checksum in the pinned manifest")
    for url, expected in artifacts:
        prepare_archive(url, expected, cache_path)


def configured(root, config):
    """Before an admitted lane or command starts, on the Mac that runs it (plugins.PREPARE_LANE): the archives of the
    packages the project's githubArtifacts names, and nothing for a project without the key."""
    for package in config.get("githubArtifacts", []):
        prepare(root, None if package == "." else package)


def main(arguments, project=None):
    """`qk apple github-artifacts`: the same preparation by hand, as for a build that does not run through admission or
    one that keeps its packages in a cache of its own."""
    parser = argparse.ArgumentParser(prog="qk apple github-artifacts", description="Download the release archives that "
                                     "SwiftPM needs from private GitHub repositories, check them against the checksums "
                                     "the manifests pin, and put them in SwiftPM's artifact cache.")
    parser.add_argument("packages", nargs="*", metavar="PACKAGE", help="a dependency's identity in Package.resolved, "
                        "or . for this package's own manifest (default: githubArtifacts in queuekeeper.json)")
    parser.add_argument("--cache-path", type=Path, metavar="PATH", help="the cache the build uses, as given to SwiftPM's "
                        "--cache-path or Xcode's -packageCachePath (default: SwiftPM's own)")
    args, root = parser.parse_args(arguments), Path(project or ".").resolve()
    try:
        packages = args.packages or load(root).get("githubArtifacts", [])
        if not packages: raise ValueError("name a package, or list the packages in githubArtifacts in queuekeeper.json")
        for package in packages: prepare(root, None if package == "." else package, args.cache_path)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"qk apple github-artifacts: {error}", file=sys.stderr)
        return 2
    return 0
