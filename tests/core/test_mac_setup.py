import host_isolation  # noqa: F401

import contextlib
import io
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from queuekeeper import config, mac_setup, offload_host, remote, toolchain_install


def project(name, tools, lanes):
    config.toolchains_apart(tools, lanes)
    return {"root": Path("/checkouts") / name, "revision": name[0] * 40, "toolchains": tools, "lanes": lanes}


def lane(*labels, **settings):
    return {"command": ["true"], **({"labels": list(labels)} if labels else {}), **settings}


class MacSetup(unittest.TestCase):
    """The whole of one Mac's setup, its connections replaced: nothing here reaches or changes a Mac."""

    def setUp(self):
        self.projects = {
            "book": project("book", {"book-tools": {"tools": {}}}, {"render": lane("book-tools"), "docs": lane()}),
            "game": project("game", {"metal": {"tools": {}}, "blender": {"tools": {}}},
                            {"shaders": lane("metal"), "license": lane("unity-license"), "device": lane(here="a phone")}),
            "plain": project("plain", {}, {"gate": lane()})}
        self.reading = {"takes": {}, "labels": [], "excludes": {}}
        self.failing, self.reports, self.problems = {}, {}, []
        self.installed = []
        self.planned = Mock(return_value=0)
        self.said, self.ends, self.trials = {}, {}, []
        self.zsh = Mock(return_value=[])

    def exclude(self, host, kind, name, reason):
        self.assertEqual(kind, "lanes")
        if reason is None: del self.said[name]
        else: self.said[name] = reason

    def trial(self, command, **_):
        """A trial of the last word of command, which has to be excluded meanwhile, by its installed tools."""
        lane = command[-1]
        self.assertEqual(command[-5:-1], ["remote", "run", "--host", "studio"])
        self.assertTrue([name for name in self.said if name.endswith("/" + lane)])
        self.trials.append(lane)
        return Mock(returncode=self.ends.get(lane, 0))

    def install(self, root, host, names, revision, *, approved, kept):
        self.excluded_before = dict(self.said)
        if root.name not in self.reports:
            for name in names: self.failing.pop(name, None)
        self.installed.append((root.name, names, revision, approved))
        report = self.reports.get(root.name, {})
        kept.update(report)
        return 1 if report else 0

    def run_setup(self, *arguments, **options):
        refuse = lambda host, settings, labels, **_: next((self.failing[label] for label in labels if label in self.failing), None)
        with patch.object(mac_setup, "known", return_value=(self.projects, self.problems)), \
                patch.object(remote.farm, "find", return_value={"name": "studio", "ssh": "studio.local"}), \
                patch.object(remote, "called", return_value="studio"), \
                patch.object(remote, "capacity_there", side_effect=lambda host: self.reading), \
                patch.object(remote, "toolchain_refusal", side_effect=refuse), \
                patch.object(remote, "setup", return_value=0) as common, \
                patch.object(remote, "zsh_lines", side_effect=self.zsh), \
                patch.object(remote, "plan_declared_toolchains", self.planned), \
                patch.object(toolchain_install, "install", side_effect=self.install), \
                patch.object(remote, "exclude", side_effect=self.exclude), \
                patch.object(mac_setup.subprocess, "run", side_effect=self.trial), \
                patch.object(mac_setup.worktree_ownership, "scratch",
                             side_effect=lambda root, *_: contextlib.nullcontext(root)), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            status = mac_setup.main("studio", *arguments, **options)
        self.assertTrue(common.call_args.args[3], "the common tools are only checked")
        return status, output.getvalue()

    def test_by_default_it_plans_every_project_and_installs_nothing(self):
        status, output = self.run_setup()
        self.assertEqual(status, 0, output)
        self.assertEqual([call.args[2] for call in self.planned.call_args_list], [["book-tools"], ["metal", "blender"]])
        self.assertEqual(self.installed, [])
        self.assertIn("Nothing was installed", output)
        self.assertIn("`qk farm setup studio --project book`", output)

    def test_the_plan_lists_the_zsh_lines_the_mac_lacks_and_never_fails_by_them(self):
        for answer, expected in (([offload_host.ZSH_LINES[1]], "    " + offload_host.ZSH_LINES[1]), ([], "  in place"),
                                 (None, "not known"), (remote.Unavailable("away"), "not known: away")):
            with self.subTest(answer=answer):
                self.zsh.side_effect = [answer]
                status, output = self.run_setup()
                self.assertEqual(status, 0, output)
                self.assertIn(expected, output)
                self.assertEqual("`qk farm setup studio --zsh-lines`" in output, bool(answer) and isinstance(answer, list))
                self.assertEqual(self.zsh.call_args.args[1:], (), "the plan adds nothing")

    def test_it_installs_only_what_is_named(self):
        self.assertEqual(self.run_setup(["game"], ["metal"], approved=True)[0], 0)
        self.assertEqual(self.installed, [("game", ["metal"], "g" * 40, True)])
        self.installed.clear()
        self.assertEqual(self.run_setup([], ["book-tools"])[0], 0)
        self.assertEqual(self.installed, [("book", ["book-tools"], "b" * 40, False)])
        self.planned.assert_not_called()
        for wrong in ((["nobody"], []), (["book"], ["metal"]), ([], ["none"])):
            with self.subTest(wrong=wrong), patch.object(mac_setup, "known", return_value=(self.projects, [])), \
                    patch.object(remote.farm, "find", return_value={"ssh": "x"}), self.assertRaises(ValueError):
                mac_setup.main("studio", *wrong)

    def test_one_failure_leaves_the_others_running_and_a_broken_tool_stops_them(self):
        self.reports["book"] = {"passed": False}
        status, output = self.run_setup(["book", "game"])
        self.assertEqual((status, len(self.installed)), (1, 2), output)
        self.assertIn("Needs you: book", output)
        self.installed.clear()
        self.reports["book"]["broken"] = [{"name": "node"}]
        status, output = self.run_setup(["book", "game"])
        self.assertEqual((status, len(self.installed)), (1, 1), output)
        self.assertIn("Setup stopped at book", output)

    def test_it_ends_with_the_work_the_mac_can_take_and_why_not_the_rest(self):
        self.failing["metal"] = "studio: metal: compiler: missing"
        self.reading["excludes"] = {"projects": {"plain": "kept for class"}}
        output = self.run_setup()[1].split("Work studio can take now:")[1]
        self.assertIn("book: every lane", output)
        self.assertIn("game: no lane", output)
        self.assertIn("not shaders: studio: metal: compiler: missing", output)
        self.assertIn("not license: studio lacks the label unity-license", output)
        self.assertIn("plain: no lane", output)
        self.assertIn("kept for class", output)
        self.assertNotIn("device", output.split("Not checked")[0])
        self.assertIn("done by hand on studio: Xcode", output)

    def test_a_project_that_cannot_be_read_fails_and_is_named(self):
        self.problems = ["odd: its landed queuekeeper.json cannot be read"]
        status, output = self.run_setup()
        self.assertEqual(status, 1)
        self.assertIn("problem: odd", output)

    def test_a_lane_is_tried_once_and_kept_off_the_mac_until_it_passes(self):
        self.projects["book"]["lanes"]["gate"] = {"parallel": ["render", "docs"]}
        self.failing["book-tools"] = "studio: book-tools: quarto: missing"
        self.ends["render"] = 1
        status, output = self.run_setup(["book"])
        self.assertEqual((status, self.trials), (1, ["render"]), output)
        self.assertEqual(self.excluded_before, {"book/render": mac_setup.UNTRIED}, "before the tools are there")
        self.assertEqual(self.said, {"book/render": mac_setup.UNTRIED})
        self.assertIn("book/render: its trial ended with exit 1", output)
        # The tools pass now, and the exclusion says that the lane is still to try.
        self.reading["excludes"] = {"lanes": dict(self.said)}
        self.ends.clear()
        status, output = self.run_setup(["book"])
        self.assertEqual((status, self.trials, self.said), (0, ["render", "render"], {}), output)

    def test_a_lane_the_mac_already_takes_or_its_owner_keeps_off_is_not_tried(self):
        self.assertEqual(self.run_setup(["book"])[0], 0)
        for kind, name in (("lanes", "game/shaders"), ("projects", "game"), ("toolchains", "metal")):
            with self.subTest(kind=kind):
                self.reading["excludes"] = {kind: {name: "too slow here"}}
                self.failing["metal"] = "studio: metal: compiler: missing"
                self.assertEqual(self.run_setup(["game"])[0], 0)
                self.assertEqual((self.trials, self.said), ([], {}))

    def test_a_lane_whose_tools_were_not_installed_is_not_tried_and_stays_off(self):
        self.failing["book-tools"] = "studio: book-tools: quarto: missing"
        self.reports["book"] = {"passed": False}
        status, output = self.run_setup(["book"])
        self.assertEqual((status, self.trials, list(self.said)), (1, [], ["book/render"]), output)
        self.assertIn("not tried, as its tools were not installed", output)

    def test_a_plan_excludes_and_tries_nothing(self):
        self.failing["metal"] = "studio: metal: compiler: missing"
        self.run_setup()
        self.assertEqual((self.trials, self.said), ([], {}))
