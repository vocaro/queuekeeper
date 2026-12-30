"""The README's screenshot script (tools/dashboard-screenshots.py): that the data it makes up still has the shape
each panel gives its script, so that a panel which changes is noticed here and not in a picture.

No browser is run here: the pictures themselves are looked at when they are retaken."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import views
from queuekeeper_dashboard import panels
from queuekeeper_sections import flow as flows, queue
from test_support import dashboard as test_dashboard

SCRIPT = Path(__file__).resolve().parents[2] / "tools/dashboard-screenshots.py"


def loaded():
    spec = importlib.util.spec_from_file_location("dashboard_screenshots", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MadeUpData(test_dashboard.Fixture):
    def setUp(self):
        super().setUp()
        self.script = loaded()

    def test_every_panel_has_a_tab_and_made_up_data(self):
        app = self.script.App()
        self.assertEqual([found["name"] for found in panels.listed()], list(self.script.TABS))
        for name in self.script.TABS:
            self.assertIsInstance(app.answer(f"/r/{self.script.REPOSITORY}/panel/{name}", {}), dict)

    def facts(self, name):
        """What a panel answers for one repository before its words are added (its facts, where it has a present step),
        which is what the made-up data stands for: the script adds the words as the server does."""
        module = panels.load(name)
        if name == "history": return module.facts(self.one)
        if name == "farm": return module.facts(self.one, {})
        if name == "activity": return module.facts(self.one, {})
        return module.data(self.one, {})

    def test_every_repositorys_made_up_data_has_the_fields_the_panel_gives_for_every_repository(self):
        app = self.script.App()
        for name in self.script.TABS:
            with self.subTest(panel=name):
                made_up = app.answer(f"/all/panel/{name}", {})
                self.assertEqual(set(made_up), set(panels.load(name).everywhere({"project": self.one}, {})))
        for name, found in self.script.MADE_UP.items():
            for tab in ("queue", "history"):
                with self.subTest(repository=name, panel=tab):
                    self.assertEqual(set(found[tab]), set(self.facts(tab)))
        (self.one.logs / "one-gate.log").parent.mkdir(parents=True, exist_ok=True)
        (self.one.logs / "one-gate.log").write_text("a line\n")
        real = panels.load("logs").everywhere({"project": self.one}, {"name": "one-gate.log", "repository": "project"})
        self.assertEqual(set(app.answer("/all/panel/logs", {"name": "one-gate.log", "repository": "orbit-game"})), set(real))

    def test_each_panels_made_up_data_has_the_fields_the_panel_gives(self):
        for name, made_up in self.script.PANELS.items():
            with self.subTest(panel=name):
                self.assertEqual(set(self.facts(name)), set(made_up))

    def test_the_made_up_logs_have_the_fields_the_logs_panel_gives(self):
        (self.one.logs / "one-gate.log").parent.mkdir(parents=True, exist_ok=True)
        (self.one.logs / "one-gate.log").write_text("a line\n")
        real = panels.load("logs").facts(self.one, {"name": "one-gate.log"})
        made_up = self.script.raw_logs({"name": "one-gate.log"})
        # Less where the server's reading of the file leads its words: the line before the chunk, and the whole index.
        self.assertEqual(set(real) - {"carry", "whole"}, set(made_up))
        self.assertEqual(set(real["logs"][0]), set(made_up["logs"][0]))
        self.assertEqual(set(self.script.raw_logs({})), set(panels.load("logs").facts(self.one, {})))

    def test_an_entry_and_a_gate_have_only_fields_the_queue_panel_shows(self):
        shown = {*queue.ENTRY, "log", "commits", "flakes", "ungated", "by", "session", "landing", "place"}
        for found in [*self.script.WAITING, *self.script.RECENT]: self.assertLessEqual(set(found), shown)
        landing = views.landing({"low": 1, "high": 2, "rounds": 1, "basis": []}, 0)
        for found in self.script.WAITING:
            if "landing" in found: self.assertEqual(set(found["landing"]), set(landing))
        for found in self.script.PANELS["queue"]["round"]["gates"]:
            self.assertLessEqual(set(found), {*flows.GATE, "role", "name", "log", "phase"})

    def test_home_is_saved_as_its_picture_with_the_flow_map_moving_over_it_unless_motion_is_reduced(self):
        from xml.dom import minidom
        drawn = ('<html data-height="1200" data-flow="50 300.5 900 200" data-flow-under="rgb(18, 23, 34)"><main>'
                 '<div class="flow-map"><svg viewBox="0 0 900 200" role="group" aria-label="Agents&#39; entries">'
                 '<path id="flow-edge-1" class="edge submit live p3" d="M0 0 C 1 1, 2 2, 3 3"></path>'
                 '<circle class="moving submit p3" r="3.5"><animateMotion dur="1.6s" begin="-0.4s" repeatCount="indefinite">'
                 '<mpath href="#flow-edge-1"></mpath></animateMotion></circle>'
                 '<a href="/r/x/queue"><title>Only x</title><rect class="node running" x="0" y="0" width="9" height="9"></rect></a>'
                 '</svg></div></main></html>')
        saved = self.script.moving(b"picture", drawn, "dark")
        document = minidom.parseString(saved)
        root = document.documentElement
        self.assertEqual((root.getAttribute("viewBox"), root.getAttribute("height")), ("0 0 1000 1200", "1200"))
        picture = document.getElementsByTagName("image")[0]
        self.assertEqual((picture.getAttribute("href"), picture.getAttribute("height")), ("data:image/png;base64,cGljdHVyZQ==", "1200"))
        # The map where the page drew it, over the picture's own, on the color it was drawn on.
        map_ = root.getElementsByTagName("svg")[0]
        self.assertEqual([map_.getAttribute(name) for name in ("x", "y", "width", "height", "viewBox")],
                         ["50", "300.5", "900", "200", "0 0 900 200"])
        self.assertEqual(map_.getElementsByTagName("rect")[0].getAttribute("fill"), "rgb(18, 23, 34)")
        self.assertIn("Agents' entries", document.getElementsByTagName("title")[0].firstChild.data)
        self.assertEqual((len(document.getElementsByTagName("a")), len(document.getElementsByTagName("title"))), (0, 1))
        self.assertEqual(len(document.getElementsByTagName("animateMotion")), 1)
        style = document.getElementsByTagName("style")[0].firstChild.data
        # The theme's colors, the Flow rules without the page's box, and the dots stilled only for reduced motion.
        self.assertIn("--card: #121722", style)
        self.assertIn(".node.running {", style)
        self.assertNotIn(".flow-map", style)
        self.assertIn("@media (prefers-reduced-motion: reduce) { .moving { display: none; } }", style)
        self.assertNotRegex(style, r"(?m)^\s*\{")  # no rule left without its selector
        self.assertNotRegex(style.split("@media")[0], r"\.moving\s*\{\s*display: none")
        self.assertNotIn("--card: #121722", self.script.moving(b"picture", drawn, "light"))
        self.assertIsNone(self.script.moving(b"picture", '<html data-height="1200"><main>no map</main></html>', "dark"))


class Served(test_dashboard.Fixture):
    def test_its_server_answers_the_page_and_the_api(self):
        import http.client
        script = loaded()
        made = script.serve("dark")
        self.addCleanup(made.server_close)
        self.addCleanup(made.shutdown)
        for path in ("/", "/api/panels", "/api/all/panel/queue", "/static/app.js"):
            connection = http.client.HTTPConnection("127.0.0.1", made.server_address[1], timeout=host_isolation.stretched(20))
            self.addCleanup(connection.close)
            connection.request("GET", path, headers={"Host": f"localhost:{made.server_address[1]}"})
            self.assertEqual(connection.getresponse().status, 200, path)


class Framed(test_dashboard.Fixture):
    def served(self, path, **options):
        import http.client
        script = loaded()
        made = script.serve("dark", **options)
        self.addCleanup(made.server_close)
        self.addCleanup(made.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", made.server_address[1], timeout=host_isolation.stretched(20))
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Host": f"localhost:{made.server_address[1]}"})
        return script, connection.getresponse().read().decode()

    def test_the_page_is_told_each_tabs_frame_and_none_when_taken_whole(self):
        script, told = self.served("/static/measure.js")
        self.assertIn(script.json.dumps(script.FRAMES), told)
        self.assertLessEqual(set(script.FRAMES), set(script.TABS))
        self.assertIn("const frame = {}[", self.served("/static/measure.js", frames={})[1])

    def test_the_cards_a_frame_leaves_out_are_hidden_by_the_stylesheet_and_shown_when_taken_whole(self):
        script, css = self.served("/static/app.css")
        hidden = script.FRAMES["queue"]["without"] + " { display: none; }"
        self.assertIn(hidden, css)
        self.assertNotIn(hidden, self.served("/static/app.css", frames={})[1])

    def test_a_page_without_what_its_frame_ends_at_is_refused(self):
        script = loaded()
        drawn = subprocess.CompletedProcess([], 0, stdout='<html data-height="900" data-fault="no" data-framed="no">')
        with patch.object(script, "chrome", return_value=drawn) as chrome:
            why, _ = script.capture("chrome", "profile", "address", Path("/nonexistent/picture.png"))
        self.assertIn("nothing its frame", why)
        chrome.assert_called_once()  # no picture was taken


class Compare(unittest.TestCase):
    def test_comparison_reports_picture_and_dom_differences_by_page(self):
        script = loaded()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "queuekeeper-workspace.json").touch()

            def draw(command):
                target = Path(command[-1])
                first = target.name == "before"
                (target / "all-queue.html").write_text("same markup")
                (target / "all-queue.png").write_bytes(b"same picture" if first else b"new picture")
                (target / "entry.html").write_text("before" if first else "after")
                (target / "entry.png").write_bytes(b"same entry picture")
                (target / "gate.html").write_text("same gate markup")
                (target / "gate.png").write_bytes(b"same gate picture")
                return subprocess.CompletedProcess(command, 0)

            with patch.object(script.subprocess, "run", side_effect=draw) as run, redirect_stdout(io.StringIO()) as said:
                code = script.compare("chrome", "dark", root)
        self.assertEqual(code, 1)
        self.assertEqual([call.args[0][-4] for call in run.call_args_list], [str(root.resolve()), str(script.CHECKOUT)])
        self.assertIn("all-queue: changed picture", said.getvalue())
        self.assertIn("entry: changed DOM", said.getvalue())
        self.assertIn("2 of 3 pages differ", said.getvalue())
        self.assertNotIn("gate:", said.getvalue())


class CheckMotion(unittest.TestCase):
    """--check-motion: that it passes when a dot is elsewhere at each time and fails when none moved. Chrome is not
    run; dots() is replaced by where it would say the dots are."""

    def setUp(self):
        self.script = loaded()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "dashboard-farm.svg").write_text("<svg/>")
        self.chrome = self.folder / "chrome"
        self.chrome.write_text("")

    def check(self, found):
        arguments = ["--out", str(self.folder), "--chrome", str(self.chrome), "--check-motion", str(self.folder / "stills")]
        with patch.object(self.script, "dots", return_value=found) as dots, patch.object(self.script, "serve") as serve, \
                redirect_stderr(io.StringIO()) as said, redirect_stdout(io.StringIO()) as told:
            code = self.script.main(arguments)
        serve.assert_not_called()
        return code, dots, said.getvalue() + told.getvalue()

    def test_dots_somewhere_else_at_each_time_pass(self):
        code, dots, said = self.check([(0, Path("a.png"), [[1, 2], [3, 4]]), (0.5, Path("b.png"), [[1, 2], [5, 6]])])
        self.assertEqual(code, 0, said)
        dots.assert_called_once_with(str(self.chrome), self.folder / "dashboard-farm.svg", self.folder / "stills")
        self.assertIn("the dots move", said)

    def test_dots_in_the_same_place_or_none_fail(self):
        code, _, said = self.check([(0, Path("a.png"), [[1, 2]]), (0.5, Path("b.png"), [[1, 2]])])
        self.assertEqual(code, 1)
        self.assertIn("every dot is where it was at 0s again at 0.5s", said)
        code, _, said = self.check([(0, Path("a.png"), []), (0.5, Path("b.png"), [])])
        self.assertEqual(code, 1)
        self.assertIn("no moving dots", said)

    def test_no_image_is_refused_before_chrome_starts(self):
        (self.folder / "dashboard-farm.svg").unlink()
        code, dots, said = self.check([])
        self.assertEqual(code, 2)
        dots.assert_not_called()
        self.assertIn("no image at", said)


class SentToAnotherMac(unittest.TestCase):
    def test_it_refuses_where_admission_sent_it_and_starts_no_browser(self):
        script = loaded()
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"QUEUEKEEPER_DISPATCHED_FROM": "Sender"}), \
                patch.object(script, "serve") as serve, redirect_stderr(io.StringIO()) as said:
            self.assertEqual(script.main(["--out", str(Path(folder) / "shots")]), 2)
            self.assertFalse((Path(folder) / "shots").exists())
        serve.assert_not_called()
        self.assertIn("not through qk admit", said.getvalue())


class Demo(test_dashboard.Fixture):
    def test_demo_answers_every_project_and_tab_without_live_data(self):
        script = loaded()
        with patch.object(script.server.registry, "known", side_effect=AssertionError("live registry")), \
                patch.object(script.server.repository, "named", side_effect=AssertionError("live repositories")), \
                patch.object(views, "queue", side_effect=AssertionError("live queue")), \
                patch.object(views, "fleet", side_effect=AssertionError("live farm")), \
                patch.object(views, "logs", side_effect=AssertionError("live logs")), \
                patch.object(script.queue_logs.farm, "read", side_effect=AssertionError("live farm settings")):
            app = script.DemoApp()
            another = script.DemoApp()
            self.assertEqual(app.answer("/repositories", {}), another.answer("/repositories", {}))
            for repository in app.answer("/repositories", {}):
                for tab in script.TABS:
                    address = f"/r/{repository['name']}/panel/{tab}"
                    with self.subTest(address=address):
                        self.assertIsInstance(app.answer(address, {}), dict)
            for tab in script.TABS:
                address = f"/all/panel/{tab}"
                self.assertEqual(app.answer(address, {}), another.answer(address, {}))
            self.assertTrue(app.answer("/r/harbor-mac/panel/queue", {})["held"])
            # When the owner inbox is available, its synthetic hold and failure must be shown together.
            inbox = app.answer("/all/panel/queue", {}).get("ownerInbox")
            if inbox is not None:
                self.assertEqual([row["repository"] for row in inbox["rows"]], ["harbor-mac", "lumen-ios"])
            with self.assertRaises(script.server.Refused) as refused:
                app.event_address("some-live-event")
            self.assertEqual(refused.exception.status, 404)
            self.assertEqual(app.answer("/r/orbit-game/panel/queue", {"entry": script.LEVEL["id"]})["detail"]["kind"], "entry")
            self.assertEqual(app.answer("/r/orbit-game/panel/queue", {"entry": "not-a-sample"})["detail"]["kind"], "missing")
            log = app.answer("/all/panel/logs", {"repository": "orbit-game", "name": script.ORBIT + "-gate.log"})
            self.assertIn("gate:", log["text"])

    def test_demo_refuses_live_routes_traversal_and_mutations(self):
        import http.client
        import json
        import threading
        script = loaded()
        made = script.demo_server()
        threading.Thread(target=made.serve_forever, daemon=True).start()
        self.addCleanup(made.server_close)
        self.addCleanup(made.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", made.server_address[1], timeout=host_isolation.stretched(20))
        self.addCleanup(connection.close)
        connection.request("GET", "/r/orbit-game/queue")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("Queuekeeper · Demo", response.read().decode())
        for method, path, status in (("GET", "/api/r/live-project/panel/queue", 404),
                                      ("GET", "/event/some-live-event", 404),
                                      ("GET", "/api/all/panel/logs?repository=live-project&name=worker.log", 404),
                                      ("GET", "/api/r/lumen-ios/panel/logs?name=%2Fetc%2Fpasswd", 404),
                                      ("GET", "/api/r/lumen-ios/panel/logs?name=..%2Foutside", 404),
                                      ("POST", "/api/r/lumen-ios/panel/queue", 405)):
            with self.subTest(path=path):
                connection.request(method, path)
                response = connection.getresponse()
                self.assertEqual(response.status, status)
                if method == "GET": self.assertIn("error", json.loads(response.read()))
                else: response.read()

    def test_demo_command_does_not_require_chrome_or_write_screenshots(self):
        script = loaded()
        with patch.object(script, "demo", return_value=0) as demo:
            self.assertEqual(script.main(["--demo", "--open", "--chrome", "/nonexistent"]), 0)
        demo.assert_called_once_with(True)
