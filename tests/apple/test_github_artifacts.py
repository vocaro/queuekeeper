"""Preparing private GitHub release archives for SwiftPM preserves pins, verifies bytes and isolates credentials."""
import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import cli as qk, config, plugins
from queuekeeper_apple import github_artifacts as artifacts


URL = "https://github.com/vocaro/StaticSVG/releases/download/0.1.1/Resvg.xcframework.zip"
BYTES = b"the pinned release archive"
SHA = hashlib.sha256(BYTES).hexdigest()
MANIFEST = f'.binaryTarget(name: "CResvg", url: "{URL}", checksum: "{SHA}")'
SECRET = "test-secret-never-log"
REVISION = "a" * 40


def setUpModule():
    # qk run sends a heavy lane to the second Mac. These tests configure none, so that a lane they run
    # never reaches the owner's; test_remote's reach a fake one.
    environment = patch.dict(os.environ, {"QUEUEKEEPER_OFFLOAD_HOST": "none"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cache = self.root / "cache"
        self.output = io.StringIO()
        self.capture = contextlib.redirect_stdout(self.output)
        self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)

    def download(self, payload=BYTES, publish=None):
        def response(path, token, accept="application/vnd.github+json"):
            self.assertEqual(token, SECRET)
            if path.endswith("/releases/tags/0.1.1"):
                return io.BytesIO(json.dumps({"assets": [{"id": 123, "name": "Resvg.xcframework.zip"}]}).encode())
            self.assertEqual(path, "repos/vocaro/StaticSVG/releases/assets/123")
            self.assertEqual(accept, "application/octet-stream")
            if publish:
                publish()
            return io.BytesIO(payload)
        with patch.object(artifacts, "token", return_value=SECRET), patch.object(artifacts, "request", side_effect=response):
            return artifacts.prepare_archive(URL, SHA, self.cache)

    def destination(self):
        return self.cache / "artifacts/https___github_com_vocaro_StaticSVG_releases_download_0_1_1_Resvg_xcframework_zip"

    def test_a_cold_api_download_populates_the_url_cache_and_a_warm_cache_needs_no_credentials(self):
        self.assertEqual(self.download(), self.destination())
        self.assertEqual(self.destination().read_bytes(), BYTES)
        with patch.object(artifacts, "token", side_effect=AssertionError("offline")):
            artifacts.prepare_archive(URL, SHA, self.cache)
        self.assertNotIn(SECRET, self.output.getvalue())
        self.assertEqual([p.name for p in self.destination().parent.iterdir()], [self.destination().name])

    def test_a_wrong_download_is_rejected_before_publication_and_removed(self):
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            self.download(b"different archive")
        self.assertEqual(list((self.cache / "artifacts").iterdir()), [])

    def test_wrong_existing_bytes_and_symlinks_are_preserved_and_refused(self):
        self.destination().parent.mkdir(parents=True)
        self.destination().write_bytes(b"wrong")
        with self.assertRaisesRegex(RuntimeError, "existing bytes were preserved"):
            self.download()
        self.assertEqual(self.destination().read_bytes(), b"wrong")
        self.destination().unlink()
        target = self.root / "archive"
        target.write_bytes(BYTES)
        self.destination().symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            self.download()
        self.assertTrue(self.destination().is_symlink())

    def test_concurrent_publication_checks_the_winners_bytes_and_never_overwrites_them(self):
        self.download(publish=lambda: self.destination().write_bytes(BYTES))
        self.destination().unlink()
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            self.download(publish=lambda: self.destination().write_bytes(b"foreign bytes"))
        self.assertEqual(self.destination().read_bytes(), b"foreign bytes")

    def test_invalid_urls_and_digests_are_refused_before_authentication_or_writes(self):
        for url, sha in [(URL.replace("https:", "http:"), SHA), (URL.replace("github.com", "example.com"), SHA),
                         (URL + "?token=secret", SHA), (URL, "not a digest")]:
            with self.subTest(url=url), patch.object(artifacts, "token", side_effect=AssertionError("not reached")):
                with self.assertRaises(ValueError):
                    artifacts.prepare_archive(url, sha, self.cache)
        self.assertFalse(self.cache.exists())

    def test_missing_and_ambiguous_assets_are_not_downloaded(self):
        asset = {"id": 1, "name": "Resvg.xcframework.zip"}
        for assets in [[], [asset, asset], [{"id": "1", "name": asset["name"]}]]:
            with patch.object(artifacts, "token", return_value=SECRET), \
                    patch.object(artifacts, "api_json", return_value={"assets": assets}):
                with self.assertRaisesRegex(RuntimeError, "missing or ambiguous"):
                    artifacts.prepare_archive(URL, SHA, self.cache)
        self.assertFalse(self.cache.exists())

    def test_pinned_dependency_manifest_is_read_at_its_full_commit_and_not_executed(self):
        resolved = {"pins": [{"identity": "staticsvg", "location": "https://github.com/vocaro/StaticSVG.git",
                              "state": {"revision": REVISION, "version": "0.1.3"}}]}
        (self.root / "Package.resolved").write_text(json.dumps(resolved))
        data = {"encoding": "base64", "content": base64.b64encode(MANIFEST.encode()).decode()}
        with patch.object(artifacts, "token", return_value=SECRET), patch.object(artifacts, "api_json", return_value=data) as api, \
                patch.object(artifacts, "prepare_archive") as prepare:
            artifacts.prepare(self.root, "StaticSVG", self.cache)
        self.assertEqual(api.call_args.args, (f"repos/vocaro/StaticSVG/contents/Package.swift?ref={REVISION}", SECRET))
        prepare.assert_called_once_with(URL, SHA, self.cache)
        resolved["pins"][0]["state"]["revision"] = "main"
        (self.root / "Package.resolved").write_text(json.dumps(resolved))
        with self.assertRaisesRegex(ValueError, "full commit"):
            artifacts.manifest(self.root, "StaticSVG")

    def test_its_own_manifest_is_read_from_the_checkout(self):
        (self.root / "Package.swift").write_text(MANIFEST)
        with patch.object(artifacts, "prepare_archive") as prepare:
            artifacts.prepare(self.root, cache_path=self.cache)
        prepare.assert_called_once_with(URL, SHA, self.cache)

    def test_a_manifest_with_no_pinned_archive_is_refused(self):
        (self.root / "Package.swift").write_text('.binaryTarget(name: "CResvg", path: "Resvg.xcframework")')
        with self.assertRaisesRegex(ValueError, "No literal GitHub binary artifact"):
            artifacts.prepare(self.root, cache_path=self.cache)

    def configure(self, **keys):
        (self.root / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "test", "plugins": ["queuekeeper_apple"], **keys}))

    def test_the_command_prepares_the_packages_it_names_or_the_configured_ones_and_reports_failures(self):
        self.configure(githubArtifacts=["StaticSVG", "."])
        with patch.object(artifacts, "prepare") as prepare:
            self.assertEqual(artifacts.main([], self.root), 0)
            self.assertEqual([call.args for call in prepare.call_args_list],
                             [(self.root.resolve(), "StaticSVG", None), (self.root.resolve(), None, None)])
            prepare.reset_mock()
            self.assertEqual(artifacts.main(["Other", "--cache-path", str(self.cache)], self.root), 0)
            prepare.assert_called_once_with(self.root.resolve(), "Other", self.cache)
        with patch.object(artifacts, "prepare", side_effect=ValueError("bad pin")), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(artifacts.main([], self.root), 2)
        self.assertIn("bad pin", error.getvalue())
        self.configure()
        with contextlib.redirect_stderr(io.StringIO()) as error: self.assertEqual(artifacts.main([], self.root), 2)
        self.assertIn("name a package", error.getvalue())

    def test_configuration_accepts_only_explicit_distinct_package_names(self):
        for names in [["StaticSVG"], ["."], []]:
            self.configure(githubArtifacts=names)
            self.assertEqual(config.load(self.root)["githubArtifacts"], names)
        for names in ["StaticSVG", ["StaticSVG", "StaticSVG"], ["../other"], [None]]:
            self.configure(githubArtifacts=names)
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "githubArtifacts"):
                config.load(self.root)

    def test_a_project_without_the_key_prepares_nothing(self):
        with patch.object(artifacts, "prepare", side_effect=AssertionError("not asked for")):
            artifacts.configured(self.root, {"name": "test"})

    def test_heavy_lanes_and_arbitrary_admitted_commands_prepare_artifacts_before_building(self):
        events = []
        settings = {"name": "test", "githubArtifacts": ["StaticSVG"], "lanes": {
            "build": {"command": ["builder"], "resource": "heavy"},
            # A light lane is admitted as heavy work (2026-11-07); a self lane, whose script admits its parts, is not.
            "docs": {"command": ["docs"], "resource": "light"},
            "own": {"command": ["own"], "resource": "self"},
            "suites": {"parallel": ["build"], "resource": "heavy"}}}
        def run(*_, **kwargs):
            events.append("build")
            if kwargs.get("log_path"):
                kwargs["log_path"].write_text("completed\n")
            return 0
        from unittest.mock import Mock
        with patch.object(qk, "load", return_value=settings), patch.object(qk, "source_identity", return_value={}), \
                patch.object(plugins, "PREPARE_LANE", [artifacts.configured]), \
                patch.object(qk.resources, "Admission", side_effect=lambda *_, **__: contextlib.nullcontext(Mock())), \
                patch.object(artifacts, "prepare", side_effect=lambda *_: events.append("prepare")), \
                patch.object(qk.processes, "run", side_effect=run), \
                patch.object(qk.processes, "supervise", side_effect=run), patch.object(qk.parallel, "lanes", side_effect=run):
            for arguments, expected in [(["run", "build"], ["prepare", "build"]),
                    (["run", "docs"], ["prepare", "build"]), (["run", "own"], ["build"]),
                    (["run", "suites"], ["prepare", "build"]),
                    (["admit", "--", "builder"], ["prepare", "build"])]:
                events.clear()
                self.assertEqual(qk.main(["--project", str(self.root), *arguments]), 0)
                self.assertEqual(events, expected)
            with patch.object(artifacts, "prepare", side_effect=RuntimeError("credential unavailable")), \
                    contextlib.redirect_stderr(io.StringIO()):
                events.clear()
                self.assertEqual(qk.main(["--project", str(self.root), "run", "build"]), 2)
                self.assertEqual(events, [], "an unauthenticated build never starts")
                receipt = json.loads((self.root / ".build/queuekeeper/build/source.json").read_text())
                self.assertEqual(receipt["outcome"], "failed-or-interrupted")


class Answer:
    """The socket of an HTTP answer: these bytes, then failure when one is given, else the connection's end."""
    def __init__(self, sent, failure=None):
        self.sent, self.failure = sent, failure

    def makefile(self, *_):
        answer = self
        class Stream(io.RawIOBase):
            def readable(self): return True

            def readinto(self, buffer):
                chunk, answer.sent = answer.sent[:len(buffer)], answer.sent[len(buffer):]
                if not chunk and answer.failure: raise answer.failure
                buffer[:len(chunk)] = chunk
                return len(chunk)
        return io.BufferedReader(Stream())


def answer(body, length=None, failure=None):
    """The HTTPResponse urllib would return for a body, cut short when length says more was to come."""
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body) if length is None else length}\r\n\r\n".encode()
    response = http.client.HTTPResponse(Answer(head + body, failure))
    response.begin()
    return response


class RetryTests(unittest.TestCase):
    """A connection that fails is tried again, an answer is not. Nothing here opens a connection or sleeps."""
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache = Path(self.temporary.name)
        self.now, self.pauses, self.takes = 0, [], 0
        self.said = io.StringIO()

    def sleep(self, seconds, _):
        self.pauses.append(seconds)
        self.now += seconds

    def exchange(self, outcomes, act):
        """act() while each opened request takes self.takes seconds and has the next of outcomes; the requests made."""
        outcomes, made = iter(outcomes), []
        def opened(_, query, timeout):
            made.append(query.full_url)
            self.now += self.takes
            outcome = next(outcomes)
            if isinstance(outcome, Exception): raise outcome
            return outcome
        with patch.object(urllib.request.OpenerDirector, "open", opened), \
                patch.object(artifacts, "token", return_value=SECRET), \
                patch.object(artifacts, "stoppable_sleep", self.sleep), \
                patch.object(artifacts, "monotonic", lambda: self.now), \
                contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(self.said):
            try:
                self.result = act()
            finally:
                self.assertNotIn(SECRET, self.said.getvalue())
        return made

    def ask(self):
        return artifacts.api_json("repos/test", SECRET)

    def http_error(self, code):
        error = urllib.error.HTTPError("https://api.github.com/repos/test", code, "no", {}, io.BytesIO())
        self.addCleanup(error.close)
        return error

    def test_a_brief_connection_failure_is_tried_again_and_said(self):
        for failure in [urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")),
                        urllib.error.URLError(TimeoutError("timed out")), TimeoutError("timed out"),
                        ConnectionResetError(54, "reset"), http.client.RemoteDisconnected("closed"),
                        http.client.BadStatusLine("HT"), ssl.SSLEOFError(8, "EOF"),
                        answer(b'{"a":', length=8), answer(b'{"a":', length=8, failure=TimeoutError("timed out"))]:
            with self.subTest(failure=failure):
                self.pauses, self.said = [], io.StringIO()
                self.assertEqual(len(self.exchange([failure, answer(b'{"a": 1}')], self.ask)), 2)
                self.assertEqual(self.result, {"a": 1})
                self.assertEqual(self.pauses, [2])
                self.assertRegex(self.said.getvalue(), r"could not be reached \(\w+\); trying again in 2 s")

    def test_an_http_error_or_an_untrusted_certificate_fails_at_once(self):
        for failure, message in [*((self.http_error(code), f"HTTP {code}") for code in (401, 403, 404, 500)),
                                 (urllib.error.URLError(ssl.SSLCertVerificationError(1, "expired")), "certificate")]:
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                self.exchange([failure], self.ask)
        self.assertEqual(self.pauses, [])

    def test_a_lasting_failure_ends_after_a_few_tries_and_a_bounded_time(self):
        def refused(): return urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        with self.assertRaisesRegex(RuntimeError, r"could not be reached \(ConnectionRefusedError\); tries made: 4"):
            self.exchange([refused() for _ in range(4)], self.ask)
        self.assertEqual(self.pauses, [2, 5, 10])
        self.now, self.pauses, self.takes = 0, [], 60  # each try waits out its timeout
        with self.assertRaisesRegex(RuntimeError, "tries made: 2"):
            self.exchange([TimeoutError("timed out") for _ in range(2)], self.ask)
        self.assertEqual(self.pauses, [2])

    def test_a_download_that_breaks_off_starts_over_and_leaves_only_the_whole_archive(self):
        release = json.dumps({"assets": [{"id": 123, "name": "Resvg.xcframework.zip"}]}).encode()
        for failure in [None, ConnectionResetError(54, "reset")]:
            with self.subTest(failure=failure):
                broken = answer(b"X" * 10, length=len(BYTES), failure=failure)
                made = self.exchange([answer(release), broken, answer(BYTES)],
                                     lambda: artifacts.prepare_archive(URL, SHA, self.cache))
                self.assertEqual(len(made), 3)
                self.assertEqual(made[1], made[2])
                self.assertEqual(self.result.read_bytes(), BYTES)
                self.assertEqual(list(self.result.parent.iterdir()), [self.result])
                self.result.unlink()

    def test_a_failure_to_write_the_archive_is_not_taken_for_the_connections(self):
        class Full(io.BytesIO):
            def write(self, _): raise OSError(28, "No space left on device")
        with self.assertRaisesRegex(OSError, "No space left"):
            self.exchange([answer(BYTES)], lambda: artifacts.fetch(
                "repos/test", SECRET, lambda response: artifacts.save(response, Full())))
        self.assertEqual(self.pauses, [])


class CredentialsTests(unittest.TestCase):
    def test_explicit_token_wins_then_gh_then_the_noninteractive_git_helper(self):
        with patch.dict(os.environ, {"GH_TOKEN": SECRET}, clear=True), patch.object(subprocess, "run") as run:
            self.assertEqual(artifacts.token(), SECRET)
            run.assert_not_called()
        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run", return_value=
                subprocess.CompletedProcess([], 0, SECRET + "\n", "")):
            self.assertEqual(artifacts.token(), SECRET)
        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run", side_effect=[
                FileNotFoundError(), subprocess.CompletedProcess([], 0, f"username=reader\npassword={SECRET}\n", "")]) as run:
            self.assertEqual(artifacts.token(), SECRET)
        self.assertEqual(run.call_args.kwargs["input"], "protocol=https\nhost=github.com\n\n")
        self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run", side_effect=FileNotFoundError()):
            with self.assertRaisesRegex(RuntimeError, "read credentials unavailable"):
                artifacts.token()

    def test_redirects_strip_credentials_across_hosts_and_refuse_plain_http(self):
        request = urllib.request.Request("https://api.github.com/repos/test", headers={"Authorization": SECRET})
        redirect = artifacts.Redirect()
        target = redirect.redirect_request(request, None, 302, "Found", {}, "https://release-assets.githubusercontent.com/file")
        self.assertFalse(target.has_header("Authorization"))
        target = redirect.redirect_request(request, None, 302, "Found", {}, "https://api.github.com/other")
        self.assertEqual(target.get_header("Authorization"), SECRET)
        with self.assertRaisesRegex(RuntimeError, "outside HTTPS"):
            redirect.redirect_request(request, None, 302, "Found", {}, "http://example.com/file")


if __name__ == "__main__":
    unittest.main()
