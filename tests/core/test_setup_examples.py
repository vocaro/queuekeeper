"""The project configurations and agent rules agents copy from the setup instructions must be usable."""
import json
from pathlib import Path
import re
import sys
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import agent_setup, config

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_PLUGINS = {"doc/user_guide.md": [], "README.md": ["queuekeeper_apple"]}
# A whole configuration, at any indentation, as in a list item; fragments and --json results are tagged plain json.
EXAMPLE = re.compile(r"^([ \t]*)```json queuekeeper\.json[ \t]*\n(.*?)^\1```", re.M | re.S)
RULE_BLOCK = re.compile(r"^```markdown[ \t]*([^\n]*)\n(.*?)^```", re.M | re.S)


def examples(text):
    return [textwrap.dedent(found.group(2)) for found in EXAMPLE.finditer(text)]


def rule_problems(guide):
    """How the rules under "Tell your agents" differ from the ones `qk agents setup` writes."""
    section = guide[guide.index("### Tell your agents"):]
    section = section[:section.index("\n### ")]
    blocks = RULE_BLOCK.findall(section)
    problems = [f"the user guide gives the rule for {mode} {count} times: give it once, in a block tagged "
                f"`markdown {mode}`, word for word agent_setup.RULES"
                for mode in agent_setup.RULES if (count := sum(tag == mode for tag, _ in blocks)) != 1]
    for tag, body in blocks:
        if tag not in agent_setup.RULES:
            problems.append(f"a rule block is tagged `markdown {tag}`: tag it with a key of agent_setup.RULES")
        elif body != agent_setup.RULES[tag]:
            problems.append(f"the user guide's rule for {tag} differs from agent_setup.RULES[{tag!r}]: "
                            "copy the generated rule word for word")
    return problems


def example_problems(name, text):
    """What is wrong with the whole configurations in the document called name."""
    found, problems = examples(text), []
    if not found: return [f"{name} has no setup example: tag a whole configuration `json queuekeeper.json`"]
    for index, example in enumerate(found, start=1):
        try: project = config.parse(example)
        except ValueError as error:
            problems.append(f"{name} example {index} is refused: {error}")
            continue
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


class SetupExamples(unittest.TestCase):
    def test_setup_configurations_are_accepted_with_the_documented_plugins(self):
        # The user guide demonstrates the core; the README demonstrates iOS with the Apple plugin.
        # The json queuekeeper.json tag identifies whole configurations among fragments and --json results
        # that may also give schemaVersion (vocaro/queuekeeper#272).
        schema = json.loads((ROOT / "schemas/queuekeeper.schema.json").read_text())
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

    def test_the_guides_agent_rules_are_the_generated_ones(self):
        self.assertEqual(rule_problems((ROOT / "doc/user_guide.md").read_text()), [])

    def test_a_changed_or_missing_rule_is_reported_by_mode(self):
        guide = (ROOT / "doc/user_guide.md").read_text()
        for mode, rule in agent_setup.RULES.items():
            block = f"```markdown {mode}\n{rule}```"
            for altered in (rule.replace("main", "trunk", 1), None):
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
