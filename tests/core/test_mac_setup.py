import host_isolation  # noqa: F401

import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from queuekeeper import config, farm, mac_setup, offload_host, remote, toolchain_install


def project(name, tools, lanes):
    config.toolchains_apart(tools, lanes)
    return {"root": Path("/checkouts") / name, "revision": name[0] * 40, "toolchains": tools, "lanes": lanes}


def sources(root, names):
    """remote.sibling_sources for folders that have an origin, without reading any checkout of them."""
    return [(name, f"git clone {name}", f"https://github.com/example/{name}.git", None) for name in names]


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
        self.siblings = Mock(return_value=0)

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

    def install(self, root, host, names, revision, *, approved, kept, bootstrap):
        self.assertFalse(bootstrap)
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
                patch.object(remote, "setup_siblings", self.siblings), \
                patch.object(remote, "sibling_sources", side_effect=sources), \
                patch.object(remote, "plan_declared_toolchains", self.planned), \
                patch.object(toolchain_install, "install", side_effect=self.install), \
                patch.object(remote, "exclude", side_effect=self.exclude), \
                patch.object(mac_setup.subprocess, "run", side_effect=self.trial), \
                patch.object(mac_setup.worktree_ownership, "scratch",
                             side_effect=lambda root, *_: contextlib.nullcontext(root)), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            status = mac_setup.main("studio", *arguments, **options)
        self.assertTrue(common.call_args.args[2], "the common tools are only checked")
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

    def test_the_folders_of_the_projects_named_are_cloned_before_any_trial_and_a_plan_only_lists_them(self):
        # A project that declares no toolchain can be named for its folders alone.
        self.projects["plain"]["siblings"] = ["kit", "tools"]
        self.projects["game"]["siblings"] = ["kit"]
        names = lambda: [source[0] for source in self.siblings.call_args.args[1]]
        self.assertEqual(self.run_setup()[0], 0)
        self.assertEqual((names(), self.siblings.call_args.args[2]), (["kit", "tools"], False))
        self.assertEqual(self.run_setup(["plain"])[0], 0)
        self.assertEqual((names(), self.siblings.call_args.args[2], self.installed), (["kit", "tools"], True, []))
        self.siblings.reset_mock()
        self.assertEqual(self.run_setup(["book"])[0], 0)
        self.siblings.assert_not_called()
        self.installed.clear()
        self.siblings.return_value = 1
        status, output = self.run_setup(["game"])
        self.assertEqual((status, self.installed, self.trials, self.said), (1, [], [], {}), output)
        self.assertIn("Setup stopped before any project's tools or trials", output)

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


class PowerTests(unittest.TestCase):
    # Captured from pmset -g custom on a laptop. Only the AC system timer matters.
    laptop = """Battery Power:
 Sleep On Power Button 1
 powermode            2
 standby              1
 ttyskeepawake        1
 hibernatemode        3
 powernap             1
 hibernatefile        /var/vm/sleepimage
 displaysleep         5
 womp                 1
 networkoversleep     0
 sleep                1
 lessbright           1
 tcpkeepalive         1
 disksleep            10
AC Power:
 Sleep On Power Button 1
 powermode            0
 standby              1
 ttyskeepawake        1
 hibernatemode        3
 powernap             1
 hibernatefile        /var/vm/sleepimage
 displaysleep         10
 womp                 1
 networkoversleep     0
 sleep                0
 tcpkeepalive         1
 disksleep            10
"""
    desktop = "AC Power:\n displaysleep 20\n sleep 15\nUPS Power:\n sleep 1\n"
    read = ["/usr/bin/pmset", "-g", "custom"]
    write = ["/usr/bin/sudo", "-n", "/usr/bin/pmset", "-c", "sleep", "0"]

    def check(self, *outputs, apply=True, expected="NEW"):
        with patch.object(offload_host, "hardware_id", return_value="NEW"), \
                patch.object(offload_host, "output", side_effect=outputs) as output:
            answer = offload_host.answer({"farmPower": {"expected": expected, "apply": apply}})
        self.commands = [call.args[0] for call in output.call_args_list]
        return answer

    def test_plan_and_already_awake_read_only(self):
        for profile, apply, minutes in [(self.laptop, True, 0), (self.desktop, False, 15)]:
            self.assertEqual(self.check(profile, apply=apply), {"id": "NEW", "previous": minutes, "sleep": minutes})
            self.assertEqual(self.commands, [self.read])

    def test_changes_only_ac_system_sleep_and_verifies_the_result(self):
        self.assertEqual(self.check(self.desktop, "", self.desktop.replace("15", "0")),
                         {"id": "NEW", "previous": 15, "sleep": 0})
        self.assertEqual(self.commands, [self.read, self.write, self.read])

    def test_denied_or_ineffective_change_reports_an_operator_step(self):
        for results in [(None,), ("", self.desktop), ("", None)]:
            error = self.check(self.desktop, *results)["error"]
            self.assertIn("sudo /usr/bin/pmset -c sleep 0", error)
            self.assertIn("15", error)

    def test_unknown_ac_timer_cannot_trigger_a_write(self):
        for profile in (None, "Battery Power:\n sleep 0", "AC Power:\n disksleep 0\nUPS Power:\n sleep 0",
                        "AC Power:\n sleep -1", "AC Power:\n sleep 1\n sleep 0"):
            self.assertIn("pmset -g custom", self.check(profile)["error"])
            self.assertEqual(self.commands, [self.read])

    def test_requires_a_matching_receiver_and_an_operator(self):
        for expected in ("OTHER", None):
            self.assertIn("error", self.check(expected=expected))
        self.assertIn("error", self.check(apply="false"))
        with patch.dict(os.environ, {"QUEUEKEEPER_LANE": "gate"}):
            self.assertIn("operator", self.check()["error"])


class NewMac(unittest.TestCase):
    """Use the real farm file, with the two SSH endpoints and the trial process replaced."""

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"HEAVY_SLOT_DIR": folder}))
        self.projects = {"book": project("book", {"tools": {"tools": {}}}, {"render": lane("tools")})}
        self.problems = []
        self.machine = {"id": "NEW", "name": "Studio"}
        self.reading = {"takes": {}, "labels": [], "excludes": {"lanes": {}}}
        self.events = []
        self.tools = False
        self.fail_at = None
        self.stub(mac_setup, "known", return_value=(self.projects, self.problems))
        self.stub(offload_host, "hardware_id", return_value="HERE")
        self.power = {"id": "NEW", "previous": 0, "sleep": 0}
        self.probe = self.stub(remote, "ask", side_effect=self.answer)
        self.stub(remote, "capacity_there", return_value=self.reading)
        self.stub(remote, "zsh_lines", return_value=[])
        self.stub(remote, "plan_declared_toolchains", return_value=0)
        self.stub(remote, "toolchain_refusal", side_effect=lambda *a, **k: None if self.tools else "missing")
        self.stub(remote, "setup", side_effect=self.common)
        self.stub(toolchain_install, "install", side_effect=self.install)
        self.stub(remote, "exclude", side_effect=self.exclude)
        self.stub(mac_setup.worktree_ownership, "scratch", side_effect=lambda root, *_: contextlib.nullcontext(root))
        self.stub(mac_setup.subprocess, "run", side_effect=self.run_there)

    def stub(self, module, name, **kwargs):
        return self.enterContext(patch.object(module, name, **kwargs))

    def answer(self, host, request, **options):
        if "farmPower" in request:
            self.assertEqual(request["farmPower"]["expected"], "NEW")
            return self.power
        return self.machine

    def common(self, host, named, check, **kwargs):
        self.assertEqual(host, "new.local")
        self.events.append("check" if check else "common")
        return int(self.fail_at == "common")

    def exclude(self, host, kind, name, reason):
        lanes = self.reading["excludes"]["lanes"]
        if reason: lanes[name] = reason
        else: del lanes[name]

    def install(self, *args, **kwargs):
        self.assertTrue(kwargs["bootstrap"])
        self.assertFalse(farm.read())
        self.assertIn("book/render", self.reading["excludes"]["lanes"])
        self.events.append("install")
        self.tools = self.fail_at != "install"
        return int(not self.tools)

    def run_there(self, command, **options):
        self.assertFalse(farm.read())
        self.assertEqual(command[command.index("--host") + 1], "new.local")
        self.events.append("trial" if "run" in command else "smoke")
        return Mock(returncode=int(self.events[-1] == self.fail_at))

    def setup_mac(self, *opts):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            status = farm.main(["setup", "new.local", "--add", "--name", "worker", *opts])
        return status, output.getvalue()

    def test_the_mac_joins_only_after_its_tools_and_trial_pass_and_a_repeat_keeps_its_pause(self):
        status, output = self.setup_mac()
        self.assertEqual(status, 0, output)
        self.assertLess(self.events.index("common"), self.events.index("install"))
        self.assertLess(self.events.index("install"), self.events.index("trial"))
        self.assertEqual(farm.find("worker")["id"], "NEW")
        self.assertEqual(self.probe.call_args_list[-2].args[1], {"farmPower": {"expected": "NEW", "apply": True}})
        self.assertEqual(self.probe.call_args.args[1]["join"]["expected"], "NEW")
        farm.pause("worker")
        self.events.clear()
        self.power.update(previous=20, sleep=20)
        self.assertEqual(self.setup_mac("--plan")[0], 0)
        self.assertEqual(self.probe.call_args.args[1], {"farmPower": {"expected": "NEW", "apply": False}})
        self.power["sleep"] = 0
        status, output = self.setup_mac()
        self.assertEqual(status, 0, output)
        self.assertIn("20 min", output)
        self.assertEqual(self.probe.call_args.args[1], {"farmPower": {"expected": "NEW", "apply": True}})
        self.assertEqual((self.events, farm.destinations()), ([], ()))

    def test_a_mac_without_a_folder_its_projects_load_from_does_not_join(self):
        self.projects["book"]["siblings"] = ["kit"]
        self.stub(remote, "sibling_sources", side_effect=sources)
        siblings = self.stub(remote, "setup_siblings", return_value=1)
        status, output = self.setup_mac()
        self.assertEqual((status, self.events, farm.read()), (1, ["common"], []), output)
        self.assertTrue(siblings.call_args.args[2])
        self.assertEqual(self.setup_mac("--plan")[0], 1)
        self.assertFalse(siblings.call_args.args[2])
        siblings.return_value = 0
        self.assertEqual(self.setup_mac()[0], 0)
        self.assertEqual(farm.find("worker")["id"], "NEW")

    def test_a_plan_does_not_install_try_or_join(self):
        self.power.update(previous=10, sleep=10)
        status, output = self.setup_mac("--plan", "--project", "book")
        self.assertEqual(status, 0, output)
        self.assertEqual((self.events, farm.read()), (["check"], []))
        self.assertIn("would disable automatic system sleep on AC power", output)
        self.assertIn("10 min", output)
        self.assertEqual([call.args[1] for call in self.probe.call_args_list],
                         [{"join": {"inspect": True}}, {"farmPower": {"expected": "NEW", "apply": False}}])

    def test_neither_add_command_registers_without_verified_ac_power(self):
        self.projects.clear()
        self.projects["plain"] = project("plain", {}, {"gate": lane()})
        for reply in ({"error": "administrator required"}, {"id": "NEW", "previous": 5, "sleep": 5},
                      {"id": "OTHER", "previous": 0, "sleep": 0}, {"id": "NEW"}):
            self.power = reply
            for command in (["setup", "new.local", "--add"], ["add", "new.local"]):
                with self.subTest(command=command, reply=reply), contextlib.redirect_stdout(io.StringIO()) as output, \
                        contextlib.redirect_stderr(output):
                    self.assertNotEqual(farm.main(command), 0)
                    self.assertIn(reply.get("error", "AC sleep timer"), output.getvalue())
                    self.assertFalse(farm.read())
                    self.assertEqual(self.probe.call_args.args[1], {"farmPower": {"expected": "NEW", "apply": True}})

    def test_setup_uses_the_toolkits_platform_checks_and_never_loads_a_project_plugin(self):
        self.projects["book"]["plugins"] = ["queuekeeper_apple", "custom_plugin",
                                             {"module": "queuekeeper_android", "path": "../project"}]
        with patch.object(mac_setup.plugins, "load") as load:
            status, output = self.setup_mac("--plan")
        self.assertEqual(status, 0, output)
        load.assert_called_once_with(["queuekeeper_apple"])

    def test_the_operator_cannot_install_from_a_lane_or_mix_a_plan_with_an_install(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_LANE": "gate"}):
            self.assertEqual(self.setup_mac()[0], 2)
        self.assertEqual(self.setup_mac("--plan", "--allow-shared-changes")[0], 2)
        self.assertEqual(self.setup_mac("--zsh-lines")[0], 2)
        self.probe.assert_not_called()

    def test_a_failed_common_check_never_reaches_project_installs(self):
        self.fail_at = "common"
        status, output = self.setup_mac()
        self.assertEqual(status, 1, output)
        self.assertNotIn("install", self.events)
        self.assertIn("not added", output)
        self.assertFalse(farm.read())

    def test_repeating_after_a_failed_install_then_trial_retries_that_lane(self):
        for failure in ("install", "trial", None):
            self.fail_at = failure
            status, output = self.setup_mac("--project", "book")
            self.assertEqual(status, int(bool(failure)), output)
            self.assertEqual(bool(farm.read()), failure is None)
        self.assertEqual(self.events.count("trial"), 2)

    def test_a_mac_with_no_declared_tools_still_has_to_run_an_admitted_command(self):
        self.projects.clear()
        self.projects["plain"] = project("plain", {}, {"gate": lane()})
        self.fail_at = "smoke"
        self.assertEqual(self.setup_mac()[0], 1)
        self.assertIn("smoke", self.events)
        self.probe.assert_called_once()
        self.assertFalse(farm.read())

    def test_a_final_tool_check_can_still_keep_the_mac_out(self):
        results = iter(["missing", None, "no longer works"])
        with patch.object(remote, "toolchain_refusal", side_effect=lambda *a, **kw: next(results)):
            status, output = self.setup_mac()
        self.assertEqual(status, 1, output)
        self.assertIn("Final check of book failed: no longer works", output)
        self.assertNotIn("smoke", self.events)
        self.assertFalse(farm.read())

    def test_a_changed_identity_or_an_unreadable_inventory_cannot_join(self):
        self.problems.append("book: cannot fetch")
        self.assertEqual(self.setup_mac()[0], 1)
        self.assertFalse(farm.read())
        self.problems.clear()
        self.probe.side_effect = [self.machine, self.power, {"id": "OTHER", "name": "Studio"}]
        self.assertNotEqual(self.setup_mac()[0], 0)
        self.assertFalse(farm.read())

    def test_local_and_duplicate_macs_never_reach_installation(self):
        self.machine["id"] = "HERE"
        self.assertEqual(self.setup_mac()[0], 2)
        self.machine["id"] = "NEW"
        farm.add("other", "other", join=lambda _: self.machine)
        self.assertEqual(self.setup_mac()[0], 2)
        self.assertEqual(self.events, [])
