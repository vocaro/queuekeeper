"""The project configurations and agent rules agents copy from the setup instructions must be usable."""
import json
from pathlib import Path
import re
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import agent_hooks, agent_setup, config, plugins

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_PLUGINS = {"doc/user_guide.md": [], "doc/developer_guide.md": [], "README.md": ["queuekeeper_apple"]}
# A whole configuration, at any indentation, as in a list item; fragments and --json results are tagged plain json.
EXAMPLE = re.compile(r"^([ \t]*)```json queuekeeper\.json[ \t]*\n(.*?)^\1```", re.M | re.S)
RULE_BLOCK = re.compile(r"^```markdown[ \t]*([^\n]*)\n(.*?)^```", re.M | re.S)
# What a setup example's $comment links to, so that a visitor to a project that copied it can find Queuekeeper.
HOME = "https://github.com/vocaro/queuekeeper"


def examples(text):
    return [textwrap.dedent(found.group(2)) for found in EXAMPLE.finditer(text)]


def generated_rules():
    """What `qk agents setup` writes: the rule of each mode, and what a plugin adds for a key of a project's."""
    rules = dict(agent_setup.RULES)
    for key in config.PLUGIN_AGENT_KEYS:
        agent_hooks.agent_parts({key: "Example"})
        rules[key] = "".join(text for part in plugins.AGENT_RULES if (text := part({key: "Example"})))
    return rules


def rule_problems(guide):
    """How the rules under "Tell your agents" differ from the ones `qk agents setup` writes."""
    rules = generated_rules()
    section = guide[guide.index("### Tell your agents"):]
    section = section[:section.index("\n### ")]
    blocks = RULE_BLOCK.findall(section)
    problems = [f"the user guide gives the rule for {mode} {count} times: give it once, in a block tagged "
                f"`markdown {mode}`, word for word agent_setup.RULES"
                for mode in rules if (count := sum(tag == mode for tag, _ in blocks)) != 1]
    for tag, body in blocks:
        if tag not in rules:
            problems.append(f"a rule block is tagged `markdown {tag}`: tag it with a key of agent_setup.RULES")
        elif body != rules[tag]:
            problems.append(f"the user guide's rule for {tag} differs from agent_setup.RULES[{tag!r}]: "
                            "copy the generated rule word for word")
    return problems


def simulator_problems(name, text):
    """Where the iOS examples in name do not give each simulator run a member of a declared pool."""
    problems, taken = [], False
    for index, example in enumerate(examples(text), start=1):
        project = json.loads(example)
        for lane, settings in project.get("lanes", {}).items():
            command = settings.get("command", [])
            if "xcodebuild" in command and any("iOS Simulator" in word for word in command):
                problems.append(f"{name} example {index} lane {lane} runs xcodebuild on a named simulator, which "
                                "takes no pool member: run `qk apple simulator-tests` instead")
            elif config.queuekeeper_at(command, "apple", "simulator-tests") is not None:
                taken = True
                if not project.get("simulatorPool"):
                    problems.append(f"{name} example {index} lane {lane} needs a pool: declare `simulatorPool`")
    if not taken: problems.append(f"{name} has no example lane that runs `qk apple simulator-tests`")
    return problems


def pane_problems(name, text):
    """Where name installs the Claude pane by hand from the link that only a checkout following main keeps."""
    return [f"{name} adds the Claude pane from `queuekeeper-pins`, which a release install does not keep current: "
            "use `qk agents pane setup`, or the release checkout's path"
            for line in text.splitlines()
            if line.startswith("claude plugin marketplace add") and "queuekeeper-pins" in line]


def example_problems(name, text):
    """What is wrong with the whole configurations in the document called name."""
    found, problems = examples(text), []
    if not found: return [f"{name} has no setup example: tag a whole configuration `json queuekeeper.json`"]
    for index, example in enumerate(found, start=1):
        try: project = config.parse(example)
        except ValueError as error:
            problems.append(f"{name} example {index} is refused: {error}")
            continue
        if next(iter(project)) != config.COMMENT or HOME not in project[config.COMMENT]:
            problems.append(f"{name} example {index} must start with a `{config.COMMENT}` that links to {HOME}")
        # A project that integrates through pull requests, or whose queue validates on GitHub alone, needs no gate.
        if (project.get("integration", "direct-main") != "pull-request"
                and config.validation_mode(project) != "hosted" and "gate" not in project.get("lanes", {})):
            problems.append(f"{name} example {index} needs a gate lane")
        if project.get("plugins", []) != EXAMPLE_PLUGINS[name]:
            problems.append(f"{name} example {index} must use the plugins {EXAMPLE_PLUGINS[name]}")
    # The hosted queue's whole configuration is the one an operator copies to set it up.
    if name == "doc/user_guide.md" and not problems and all(
            config.validation_mode(config.parse(example)) != "hosted" for example in found):
        problems.append(f"{name} has no hosted queue example tagged `json queuekeeper.json`")
    return problems


def unchecked(root):
    """Each document that gives a whole configuration, which this module would not read (vocaro/queuekeeper#614)."""
    return [f"{name} gives a `json queuekeeper.json` example that nothing checks: add it to EXAMPLE_PLUGINS in "
            "tests/core/test_setup_examples.py, and give it a queue.unread.paths entry that names setup-examples"
            for name in sorted(path.relative_to(root).as_posix() for pattern in ("*.md", "doc/*.md")
                               for path in root.glob(pattern))
            if name not in EXAMPLE_PLUGINS and examples((root / name).read_text())]


class SetupExamples(unittest.TestCase):
    def test_every_document_with_a_setup_example_is_checked(self):
        self.assertEqual(unchecked(ROOT), [])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "doc").mkdir()
            (root / "doc/new.md").write_text('```json queuekeeper.json\n{"schemaVersion": 1}\n```\n')
            (root / "doc/fragment.md").write_text('```json\n{"schemaVersion": 1}\n```\n')
            self.assertEqual([problem.split()[0] for problem in unchecked(root)], ["doc/new.md"])

    def test_setup_configurations_are_accepted_with_the_documented_plugins(self):
        # The user guide and the developer guide demonstrate the core; the README demonstrates iOS with the Apple plugin.
        # The json queuekeeper.json tag identifies whole configurations among fragments and --json results
        # that may also give schemaVersion (vocaro/queuekeeper#272).
        schema = json.loads((ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        isolation = schema["properties"]["lanes"]["additionalProperties"]["properties"]["isolation"]
        for name in EXAMPLE_PLUGINS:
            with self.subTest(name=name):
                text = (ROOT / name).read_text()
                self.assertEqual(example_problems(name, text), [])
                for index, example in enumerate(examples(text), start=1):
                    with self.subTest(example=index):
                        project = config.parse(example)
                        for lane in project.get("lanes", {}).values():
                            if "isolation" not in lane:
                                continue
                            request = lane["isolation"]
                            self.assertTrue(set(isolation["required"]) <= set(request) <= set(isolation["properties"]))
                            if "mode" in request:
                                self.assertIn(request["mode"], isolation["properties"]["mode"]["enum"])
                            self.assertIn(request["kind"], isolation["properties"]["kind"]["enum"])
                            profile = isolation["properties"]["profile"]
                            self.assertRegex(request["profile"], profile["pattern"])
                            self.assertLessEqual(len(request["profile"]), profile["maxLength"])

    def test_a_configuration_takes_a_comment_and_an_example_without_the_link_is_reported(self):
        project = {"schemaVersion": 1, "name": "Example"}
        self.assertEqual(config.parse(json.dumps({config.COMMENT: "a note", **project}))["name"], "Example")
        self.assertEqual(config.parse(json.dumps(project))["name"], "Example")
        with self.assertRaisesRegex(ValueError, r"\$comment must be a string"):
            config.parse(json.dumps({config.COMMENT: ["a note"], **project}))
        readme = (ROOT / "README.md").read_text()
        for changed in (re.sub(r'^ *"\$comment".*\n', "", readme, flags=re.M),
                        readme.replace(f'agents: {HOME}",', 'agents",')):
            self.assertNotEqual(changed, readme)
            self.assertIn("must start with a `$comment`", " ".join(example_problems("README.md", changed)))

    def test_the_readmes_simulator_lanes_take_pool_members(self):
        readme = (ROOT / "README.md").read_text()
        self.assertEqual(simulator_problems("README.md", readme), [])
        named = readme.replace('"qk", "apple", "simulator-tests",', '"xcodebuild", "test", "-destination", '
                               '"platform=iOS Simulator,name=iPhone 17 Pro",', 1)
        self.assertIn("takes no pool member", " ".join(simulator_problems("README.md", named)))
        unpooled = readme.replace('  "simulatorPool": "MyApp",\n', "")
        self.assertIn("declare `simulatorPool`", " ".join(simulator_problems("README.md", unpooled)))

    def test_the_readme_installs_the_pane_as_a_release_checkout_can(self):
        # The README's install is a release checkout, so its manual commands cannot use the main-following link.
        readme = (ROOT / "README.md").read_text()
        self.assertEqual(pane_problems("README.md", readme), [])
        moving = readme.replace("~/Development/queuekeeper/plugins/",
                                "~/Development/queuekeeper-pins/queuekeeper/current/plugins/")
        self.assertIn("release checkout's path", " ".join(pane_problems("README.md", moving)))

    def test_the_guides_agent_rules_are_the_generated_ones(self):
        self.assertEqual(rule_problems((ROOT / "doc/user_guide.md").read_text()), [])

    def test_a_changed_or_missing_rule_is_reported_by_mode(self):
        guide = (ROOT / "doc/user_guide.md").read_text()
        for mode, rule in generated_rules().items():
            block = f"```markdown {mode}\n{rule}```"
            for altered in ("Altered. " + rule, None):
                with self.subTest(mode=mode, removed=altered is None):
                    self.assertIn(block, guide)
                    changed = guide.replace(block, "" if altered is None else f"```markdown {mode}\n{altered}```")
                    self.assertIn(mode, " ".join(rule_problems(changed)))

    def test_a_broken_or_untagged_hosted_example_is_reported(self):
        guide = (ROOT / "doc/user_guide.md").read_text()
        hosted = next(found.group(0) for found in EXAMPLE.finditer(guide) if '"hosted"' in found.group(2))
        self.assertTrue(hosted.startswith(" "), "the control is the indented example")
        for broken, said in ((hosted.replace('"candidateChecks"', '"candidateCheck"'), "is refused"),
                             (hosted.replace("json queuekeeper.json", "json"), "no hosted queue example")):
            with self.subTest(said=said):
                self.assertIn(said, " ".join(example_problems("doc/user_guide.md", guide.replace(hosted, broken))))

    def test_a_docs_only_change_to_a_setup_document_runs_this_module(self):
        # A docs-only landing skips the gate, so each document this module reads must name its lane
        # (vocaro/queuekeeper#147).
        project = config.load(ROOT)
        for name in EXAMPLE_PLUGINS:
            with self.subTest(name=name):
                named = config.unread_named(project, [name])
                self.assertIn("setup-examples", named)
                self.assertIn(__name__.rpartition(".")[2], " ".join(project["lanes"]["setup-examples"]["command"]))


if __name__ == "__main__":
    unittest.main()
