"""`qk agents`: the rule in a project's agent instructions and the hooks of Claude Code and Codex, written, rewritten and undone without
touching anyone else's."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import agent_setup, cli

ROOT = Path(__file__).resolve().parents[2]


class Agents(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        without = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.enterContext(patch.dict(os.environ, {**without, "GIT_CONFIG_GLOBAL": os.devnull,
                                                  "GIT_CONFIG_NOSYSTEM": "1"}, clear=True))
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        (self.root / "nested").mkdir()
        self.settings = self.root / ".claude" / "settings.json"
        self.codex = self.root / ".codex" / "hooks.json"

    def qk(self, *words):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = cli.main(["--project", str(self.root / "nested"), "agents", *words])
        return status, output.getvalue()

    def test_setup_and_remove_round_trip_leaves_the_project_as_it_was(self):
        status, said = self.qk("setup", "--guard")
        self.assertEqual(status, 0, said)
        text = (self.root / "AGENTS.md").read_text()
        self.assertIn(agent_setup.RULE, text)
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["hooks"]["SessionStart"][0]["hooks"][0]["command"], "qk hook session-start")
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["matcher"], "Bash")
        self.assertEqual(self.qk("check")[0], 0)
        status, said = self.qk("remove")
        self.assertEqual(status, 0, said)
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.qk("check")[0], 1)

    def test_others_text_and_hooks_survive_setup_rerun_and_remove(self):
        (self.root / "CLAUDE.md").write_text("# Project\n\nOur own rules.\n")
        self.settings.parent.mkdir()
        theirs = {"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "make hello"}]}],
                                          "Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}
        self.settings.write_text(json.dumps(theirs))
        self.assertEqual(self.qk("setup", "--launcher", "python3 scripts/qk")[0], 0)
        self.assertEqual(self.qk("setup", "--launcher", "python3 scripts/qk")[0], 0)
        text = (self.root / "CLAUDE.md").read_text()
        self.assertTrue(text.startswith("# Project\n\nOur own rules.\n\n<!-- queuekeeper:agents begin"))
        self.assertEqual(text.count("queuekeeper:agents begin"), 1)
        settings = json.loads(self.settings.read_text())
        commands = [hook["command"] for group in settings["hooks"]["SessionStart"] for hook in group["hooks"]]
        self.assertEqual(commands, ["make hello", 'python3 "$CLAUDE_PROJECT_DIR"/scripts/qk hook session-start'])
        self.assertNotIn("PreToolUse", settings["hooks"])
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "# Project\n\nOur own rules.\n")
        self.assertEqual(json.loads(self.settings.read_text()), theirs)

    def test_an_edited_block_is_neither_rewritten_nor_removed_without_force(self):
        self.qk("setup")
        path = self.root / "AGENTS.md"
        path.write_text(path.read_text().replace("Never push to main.", "Never, ever push to main."))
        status, said = self.qk("remove")
        self.assertEqual(status, 1)
        self.assertIn("edited", said)
        self.assertIn("Never, ever", path.read_text())
        self.assertEqual(self.qk("setup")[0], 1)
        self.assertIn("Never, ever", path.read_text())
        self.assertEqual(self.qk("setup", "--force")[0], 0)
        self.assertNotIn("Never, ever", path.read_text())
        self.assertEqual(self.qk("remove")[0], 0)

    def test_a_block_of_an_earlier_rule_is_brought_up_to_date(self):
        path = self.root / "AGENTS.md"
        older = "Never push to main.\n"
        path.write_text("Intro.\n\n" + agent_setup.BEGIN.format(agent_setup.digest(older)) + "\n" + older
                        + agent_setup.END + "\n\nOutro.\n")
        self.assertIn("another version", self.qk("check")[1])
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(path.read_text(), "Intro.\n\n" + agent_setup.block() + "\nOutro.\n")

    def test_each_form_of_the_rule_is_a_section_of_labeled_bullets_with_its_own_way_to_main(self):
        # vocaro/queuekeeper#749: the hosted form was once made by replacing text of another form, which can stop matching.
        own = {}
        for mode, rule in agent_setup.RULES.items():
            with self.subTest(mode=mode):
                self.assertTrue(rule.startswith(agent_setup.HEADING))
                self.assertTrue(rule.endswith(agent_setup.TESTS_AND_BUILDS))
                own[mode] = rule[len(agent_setup.HEADING):-len(agent_setup.TESTS_AND_BUILDS)]
                self.assertIn("- Never push to main", own[mode])
                self.assertNotIn("\n\n\n", rule)
                for line in rule.splitlines()[1:]:
                    self.assertRegex(line, r"^(?:|\*\*[^*]+\*\*|- .+|  \S.*)$")
        self.assertEqual(len(set(own.values())), len(agent_setup.RULES))
        hosted = own[agent_setup.HOSTED_QUEUE_MODE]
        self.assertIn("project's queue label", hosted)
        self.assertIn("validates the combined candidate", hosted)
        self.assertNotIn("person", hosted)
        self.assertIn("A person reviews it and labels it", own[agent_setup.PULL_REQUEST_QUEUE])

    def test_a_project_with_a_simulator_pool_is_told_to_take_from_it(self):
        # vocaro/queuekeeper#676
        path = self.root / "AGENTS.md"
        self.integrate("direct-main")
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(path.read_text(), agent_setup.block())
        settings = json.loads((self.root / "queuekeeper.json").read_text())
        (self.root / "queuekeeper.json").write_text(json.dumps({**settings, "simulatorPool": "Example"}))
        self.assertIn("another version", self.qk("check")[1])
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertNotIn("which was the rule for", said)
        text = path.read_text()
        self.assertIn(agent_setup.RULE + "\n**Simulators**\n\n- Take every simulator from this project's pool", text)
        for part in ("qk apple simulator-pool take", "qk apple simulator-pool release UDID", "Never create or clone", "one from an MCP"):
            self.assertIn(part, text)
        self.assertIn("the Queuekeeper rule, current", self.qk("check")[1])
        # Another integration's rule is known as such with the plugin's part at its end.
        self.integrate("pull-request")
        status, said = self.qk("check")
        self.assertEqual(status, 1)
        self.assertIn("landing through the merge queue, but the project is integrating through pull requests", said)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(path.exists())

    def test_a_project_with_an_emulator_pool_is_told_to_take_from_it(self):
        # vocaro/queuekeeper#733
        path, settings = self.root / "AGENTS.md", self.root / "queuekeeper.json"
        settings.write_text(json.dumps({"emulatorPool": "Example"}))
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertIn(agent_setup.RULE + "\n**Emulators**\n\n- Take every emulator from this project's pool", path.read_text())
        self.assertNotIn("simulator-pool", path.read_text())
        # With both pools the block holds both rules, in one order whichever plugin a process loaded first.
        settings.write_text(json.dumps({"emulatorPool": "Example", "simulatorPool": "Example"}))
        self.assertIn("another version", self.qk("check")[1])
        self.assertEqual(self.qk("setup")[0], 0)
        text = path.read_text()
        self.assertLess(text.index("\n\n**Emulators**\n\n- Take every emulator from"),
                        text.index("\n\n**Simulators**\n\n- Take every simulator from"))
        with patch.object(agent_setup.plugins, "AGENT_RULES", agent_setup.plugins.AGENT_RULES[::-1]):
            self.assertIn("the Queuekeeper rule, current", self.qk("check")[1])
        self.assertIn("the Queuekeeper rule is current", self.qk("setup")[1])
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(path.exists())

    def test_a_plugin_that_does_not_load_leaves_the_rule_as_it_is(self):
        (self.root / "queuekeeper.json").write_text(json.dumps({"simulatorPool": "Example"}))
        with patch("queuekeeper.plugins.load", side_effect=ImportError("broken plugin")):
            for action, expected in (("setup", 2), ("check", 1)):
                status, said = self.qk(action)
                self.assertEqual(status, expected)
                self.assertIn("broken plugin", said)
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse(self.settings.exists())

    def test_doctor_notes_agents_without_a_rule_or_hooks_only_where_agents_are_used(self):
        # vocaro/queuekeeper#676
        self.assertEqual(agent_setup.doctor_notes(self.root), [])
        (self.root / "AGENTS.md").write_text("Land with `qk land`.\n")
        [note] = agent_setup.doctor_notes(self.root)
        self.assertIn("AGENTS.md holds no Queuekeeper rule", note)
        self.assertNotIn("hook", note.split("`qk agents check`")[0])
        self.settings.parent.mkdir()
        [note] = agent_setup.doctor_notes(self.root)
        self.assertIn("no Queuekeeper SessionStart or PreToolUse hook", note)
        # A missing guard alone is the project's choice.
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertEqual(agent_setup.doctor_notes(self.root), [])
        self.settings.unlink()
        [note] = agent_setup.doctor_notes(self.root)
        self.assertNotIn("Queuekeeper rule,", note)
        self.assertIn("SessionStart", note)
        # What `qk agents check` reports as unreadable is not called absent.
        self.settings.write_text("{")
        self.assertEqual(agent_setup.doctor_notes(self.root), [])

    def test_a_relative_launcher_is_anchored_on_the_project(self):
        (self.root / "scripts").mkdir()
        (self.root / "scripts/qk").write_text("")
        (self.root / "qk.py").write_text("")
        self.assertEqual(agent_setup.anchored("qk", self.root), "qk")
        self.assertEqual(agent_setup.anchored("/opt/bin/qk", self.root), "/opt/bin/qk")
        self.assertEqual(agent_setup.anchored("python3 ./scripts/qk", self.root),
                         'python3 "$CLAUDE_PROJECT_DIR"/scripts/qk')
        self.assertEqual(agent_setup.anchored("python3 qk.py", self.root), 'python3 "$CLAUDE_PROJECT_DIR"/qk.py')
        self.assertEqual(agent_setup.anchored("tools/my\\ qk", self.root), "\"$CLAUDE_PROJECT_DIR\"/'tools/my qk'")
        self.assertEqual(self.qk("setup", "--guard", "--launcher", "python3 scripts/qk")[0], 0)
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
                         'python3 "$CLAUDE_PROJECT_DIR"/scripts/qk hook pre-tool-use')
        self.assertEqual(self.qk("check")[0], 0)

    def test_a_hook_written_with_a_relative_launcher_is_caught_anchored_and_removable(self):
        self.qk("setup")
        older = {"hooks": {event: [{**({"matcher": matcher} if matcher else {}), "hooks": [
            {"type": "command", "command": f"python3 scripts/qk hook {name}", "timeout": 15}]}]
            for name, (event, matcher) in agent_setup.EVENTS.items()}}
        self.settings.write_text(json.dumps(older))
        status, said = self.qk("check")
        self.assertEqual(status, 1)
        self.assertIn("relative to the session's directory", said)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(self.settings.exists())
        self.qk("setup")
        self.settings.write_text(json.dumps(older))
        status, said = self.qk("setup", "--launcher", "python3 scripts/qk")
        self.assertEqual(status, 0, said)
        self.assertIn("anchored", said)
        commands = [hook["command"] for groups in json.loads(self.settings.read_text())["hooks"].values()
                    for group in groups for hook in group["hooks"]]
        self.assertEqual(commands, ['python3 "$CLAUDE_PROJECT_DIR"/scripts/qk hook session-start',
                                    'python3 "$CLAUDE_PROJECT_DIR"/scripts/qk hook pre-tool-use'])
        self.assertEqual(self.qk("check")[0], 0)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(self.settings.exists())

    def test_settings_that_are_not_json_are_left_as_they_are(self):
        self.settings.parent.mkdir()
        self.settings.write_text("{not json")
        status, said = self.qk("setup")
        self.assertEqual(status, 2)
        self.assertEqual(self.settings.read_text(), "{not json")

    def test_the_guard_adds_codexs_hooks_beside_the_projects_own_and_remove_takes_only_ours(self):
        # vocaro/queuekeeper#734
        theirs = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "make hello"}]}],
                            "PreToolUse": [{"matcher": "^Bash$", "hooks": [{"type": "command", "command": "make guard"}]}]}}
        self.codex.parent.mkdir()
        self.codex.write_text(json.dumps(theirs))
        for run in ("first", "again"):
            with self.subTest(run=run):
                status, said = self.qk("setup", "--guard")
                self.assertEqual(status, 0, said)
                self.assertIn("reviewed each hook with /hooks", said)
                hooks = json.loads(self.codex.read_text())["hooks"]
                # The project's entries stay first: Codex records its trust in a hook by its position.
                self.assertEqual(hooks["SessionStart"], [*theirs["hooks"]["SessionStart"], {"hooks": [
                    {"type": "command", "command": "qk hook session-start", "timeout": 15}]}])
                self.assertEqual(hooks["PreToolUse"], [*theirs["hooks"]["PreToolUse"], {"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "qk hook pre-tool-use", "timeout": 15}]}])
        self.assertIn("was there already", said)
        status, said = self.qk("check")
        self.assertEqual(status, 0, said)
        self.assertIn(f"{self.codex}: PreToolUse hook `qk hook pre-tool-use`", said)
        self.assertIn("does not see whether that was done", said)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertEqual(json.loads(self.codex.read_text()), theirs)

    def test_codexs_file_is_written_only_with_the_guard_and_goes_when_left_empty(self):
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertFalse(self.codex.exists())
        self.assertNotIn("Codex", said)
        status, said = self.qk("check")
        self.assertEqual(status, 0, said)
        self.assertIn(f"{self.codex}: PreToolUse hook absent", said)
        self.assertEqual(self.qk("setup", "--guard")[0], 0)
        self.assertTrue(self.codex.exists())
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse(self.codex.exists())

    def test_a_codex_hook_reaches_the_projects_launcher_from_any_folder(self):
        # Codex sets no $CLAUDE_PROJECT_DIR, and runs a hook in the session's folder.
        (self.root / "scripts").mkdir()
        (self.root / "scripts/qk").write_text("import sys; print(sys.argv[1:])")
        self.assertEqual(self.qk("setup")[0], 0)
        # A hook copied from Claude Code's settings names a variable that is empty there.
        self.codex.parent.mkdir()
        self.codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR"/scripts/qk hook pre-tool-use'}]}]}}))
        status, said = self.qk("check")
        self.assertEqual(status, 1)
        self.assertIn("anchors it on the checkout Git names", said)
        status, said = self.qk("setup", "--guard", "--launcher", "python3 scripts/qk")
        self.assertEqual(status, 0, said)
        without = {name: value for name, value in os.environ.items() if name != "CLAUDE_PROJECT_DIR"}
        for event, name in (("SessionStart", "session-start"), ("PreToolUse", "pre-tool-use")):
            [group] = json.loads(self.codex.read_text())["hooks"][event]
            command = group["hooks"][0]["command"]
            self.assertEqual(command, f'python3 "$(git rev-parse --show-toplevel)"/scripts/qk hook {name}')
            ran = subprocess.run(["/bin/sh", "-c", command], cwd=self.root / "nested", env=without, text=True,
                                 capture_output=True)
            self.assertEqual(ran.stdout.strip(), str(["hook", name]), ran.stderr)
        self.assertEqual(self.qk("check")[0], 0)

    def test_codex_hooks_that_are_not_json_are_left_as_they_are(self):
        self.codex.parent.mkdir()
        self.codex.write_text("{not json")
        status, said = self.qk("setup", "--guard")
        self.assertEqual(status, 2)
        self.assertIn(f"{self.codex}: left as it is", said)
        self.assertEqual(self.codex.read_text(), "{not json")
        self.assertTrue(self.settings.exists())
        self.assertEqual(self.qk("check")[0], 1)

    def integrate(self, mode):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "x", "integration": mode}))

    def test_a_pull_request_project_gets_the_pull_request_rule(self):
        self.integrate("pull-request")
        status, said = self.qk("setup", "--guard")
        self.assertEqual(status, 0, said)
        self.assertIn("integrating through pull requests", said)
        self.assertIn("merge them through a pull request", said)
        self.assertNotIn("qk land", said)
        text = (self.root / "AGENTS.md").read_text()
        self.assertIn(agent_setup.PULL_REQUEST_RULE, text)
        self.assertNotIn("qk land", text)
        self.assertEqual(self.qk("check")[0], 0)
        self.assertEqual(self.qk("remove")[0], 0)
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_changing_the_integration_is_caught_and_the_rule_rewritten(self):
        self.qk("setup")
        self.integrate("pull-request")
        status, said = self.qk("check")
        self.assertEqual(status, 1)
        self.assertIn("rule for landing through the merge queue, but the project is integrating through pull", said)
        self.assertEqual(len(agent_setup.doctor_warnings(self.root, {"integration": "pull-request"})), 1)
        self.assertEqual(agent_setup.doctor_warnings(self.root, {}), [])
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertIn("which was the rule for landing through the merge queue", said)
        self.assertIn(agent_setup.PULL_REQUEST_RULE, (self.root / "AGENTS.md").read_text())
        self.assertEqual(self.qk("check")[0], 0)
        self.assertEqual(agent_setup.doctor_warnings(self.root, {"integration": "pull-request"}), [])
        # And back: a project whose queuekeeper.json no longer says pull-request lands through the queue.
        self.integrate("direct-main")
        self.assertEqual(len(agent_setup.doctor_warnings(self.root, {})), 1)
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertIn(agent_setup.RULE, (self.root / "AGENTS.md").read_text())

    def test_a_pull_request_queue_project_gets_its_own_rule(self):
        self.integrate("pull-request-queue")
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertIn("landing labeled pull requests through the merge queue", said)
        # While origin/main is not in that mode yet, as before its first landing, the change that puts it there is
        # merged by hand (vocaro/queuekeeper#403); once it is, later pull requests are labeled.
        self.assertIn("a person merges by hand", said)
        identity = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
        subprocess.run(["git", "-C", str(self.root), "add", "queuekeeper.json"], check=True, env=identity)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "Queue mode"], check=True, env=identity)
        subprocess.run(["git", "-C", str(self.root), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        status, said = self.qk("setup")
        self.assertIn("have a person label it for the merge queue", said)
        self.assertIn(agent_setup.PULL_REQUEST_QUEUE_RULE, (self.root / "AGENTS.md").read_text())
        self.assertEqual(self.qk("check")[0], 0)
        self.integrate("pull-request")
        self.assertIn("rule for landing labeled pull requests", self.qk("check")[1])

    def test_hosted_queue_writes_the_agent_labeling_rule(self):
        self.integrate("pull-request-queue")
        path = self.root / "queuekeeper.json"
        config = json.loads(path.read_text())
        config["pullRequests"] = {"validation": "hosted"}
        path.write_text(json.dumps(config))
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertIn(agent_setup.HOSTED_QUEUE_RULE, (self.root / "AGENTS.md").read_text())
        self.assertEqual(self.qk("check")[0], 0)

    def test_pull_request_queue_settings_are_checked(self):
        from queuekeeper import config
        base = {"schemaVersion": 1, "name": "x", "integration": "pull-request-queue"}
        self.assertEqual(config.queue_label(config.parse(json.dumps(base))), "queue")
        self.assertEqual(config.queue_label(config.parse(json.dumps({**base, "pullRequests": {"label": "ship"}}))),
                         "ship")
        for settings, said in (({"label": ""}, "nonempty"), ({"labels": "x"}, "Unknown pullRequests"),
                               ("queue", "must be an object")):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, said):
                config.parse(json.dumps({**base, "pullRequests": settings}))
        checks = [{"name": "CI", "appId": 123}, {"name": "Review", "appId": 456}]
        parsed = config.parse(json.dumps({**base, "pullRequests": {"originalChecks": checks}}))
        self.assertEqual([(check.name, check.app_id) for check in config.original_checks(parsed)],
                         [("CI", 123), ("Review", 456)])
        for invalid in ([], None, [{"name": "CI"}], [{"name": "CI", "appId": True}], checks + checks):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                config.parse(json.dumps({**base, "pullRequests": {"originalChecks": invalid}}))
        with self.assertRaisesRegex(ValueError, "requires pull-request-queue"):
            config.parse(json.dumps({**base, "integration": "direct-main", "pullRequests": {"originalChecks": checks}}))
        for mode in ("hosted", "combined"):
            settings = {"validation": mode, "originalChecks": checks, "candidateChecks": checks[:1]}
            self.assertEqual(config.validation_mode(config.parse(json.dumps({**base, "pullRequests": settings}))), mode)
            with self.assertRaisesRegex(ValueError, "require"):
                config.parse(json.dumps({**base, "pullRequests": {"validation": mode}}))
        with self.assertRaisesRegex(ValueError, "requires hosted or combined"):
            config.parse(json.dumps({**base, "pullRequests": {"candidateChecks": checks}}))
        with self.assertRaisesRegex(ValueError, "Unknown integration"):
            config.parse(json.dumps({**base, "integration": "merge-queue"}))

    def test_an_unreadable_queuekeeper_json_gets_the_queues_rule(self):
        (self.root / "queuekeeper.json").write_text("{not json")
        self.assertEqual(self.qk("setup")[0], 0)
        self.assertIn(agent_setup.RULE, (self.root / "AGENTS.md").read_text())

    def test_instructions_that_contradict_the_rule_are_warned_of_and_never_edited(self):
        original = ("# Project\n"
                    "Run `python3 -m unittest discover -s tests -v` for the suite.\n"
                    "Never run python3 -m unittest here.\n"
                    "```sh\nswift test\nqk admit -- swift test\ngit push origin main\n"
                    "while pgrep qk; do sleep 5; done\nqk run gate | tail -5\n```\n")
        (self.root / "AGENTS.md").write_text(original)
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        text = (self.root / "AGENTS.md").read_text()
        self.assertTrue(text.startswith(original))
        for number, form in ((2, "python3 -m unittest discover"), (5, "swift test"), (7, "git push origin main"),
                             (8, "sleep"), (9, "| tail")):
            self.assertRegex(said, rf"warning: .*AGENTS\.md:{number}: \"[^\"\n]*{re.escape(form)}")
        self.assertEqual(said.count("warning:"), 5, said)
        status, said = self.qk("check")
        self.assertEqual(status, 0, said)  # the warnings do not change the exit status
        self.assertEqual(said.count("warning:"), 5, said)
        self.assertEqual((self.root / "AGENTS.md").read_text(), text)

    def test_a_readme_is_scanned_for_code_that_contradicts_the_rule_and_never_edited(self):
        original = ("# Project\n"
                    "Tests are run with python3 -m unittest, which we explain here.\n"
                    "Run `python3 -m unittest discover` or `qk unittest` to test.\n"
                    "Never run `swift test` here.\n"
                    "```sh\npython3 -m unittest discover -s tests\nqk admit -- swift test\n```\n"
                    "Then git push origin main.\n")
        (self.root / "Readme.md").write_text(original)
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        for number in (3, 6):
            self.assertRegex(said, rf"warning: .*Readme\.md:{number}: ")
        self.assertEqual(said.count("warning:"), 2, said)
        status, said = self.qk("check")
        self.assertEqual(said.count("warning:"), 2, said)
        self.assertEqual((self.root / "Readme.md").read_text(), original)  # the rule is never written in

    def test_a_readme_named_with_file_is_not_warned_of_twice(self):
        (self.root / "README.md").write_text("```\npython3 -m unittest\n```\n")
        said = self.qk("setup", "--file", "README.md")[1]
        self.assertEqual(said.count("warning:"), 1, said)

    def test_the_rule_block_and_prohibitions_are_not_warned_of(self):
        (self.root / "AGENTS.md").write_text("Do not use `swift test` or xcodebuild; use qk run.\n")
        status, said = self.qk("setup")
        self.assertEqual(status, 0, said)
        self.assertNotIn("warning:", said)
        self.assertNotIn("warning:", self.qk("check")[1])

    def test_pull_request_merging_is_warned_of_only_in_a_pull_request_project(self):
        (self.root / "AGENTS.md").write_text("Then run gh pr merge 5.\n")
        self.assertNotIn("warning:", self.qk("setup")[1])
        self.integrate("pull-request")
        self.assertIn("AGENTS.md:1:", self.qk("check")[1])


if __name__ == "__main__":
    unittest.main()
