"""The Codex pane's MCP entry point, shared readings and chat scope."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper_codex_pane import server as codex_pane
from queuekeeper_sections import panes

USES = ("queuekeeper_codex_pane",)

MINE = "01a26380-d426-7762-bb55-c6e1d512c39d"
OTHER = "01a26380-d426-7762-bb55-c6e1d512c39e"


class CodexPane(unittest.TestCase):
    def test_thread_entrypoint_serves_an_app_and_refreshes_through_its_tool(self):
        requests = [
            ("tools/list", {}),
            ("resources/read", {"uri": codex_pane.URI}),
            ("tools/call", {"name": "show_queue", "arguments": {"scope": "project"}, "_meta": {"threadId": MINE}}),
        ]
        source = io.StringIO("\n".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
                                       for i, (method, params) in enumerate(requests)))
        output = io.StringIO()
        with patch.object(codex_pane, "pane", return_value={"mine": [{"title": "Live entry"}]}) as reading:
            self.assertEqual(codex_pane.serve(".", source, output), 0)
        tool, resource, answer = (json.loads(line)["result"] for line in output.getvalue().splitlines())
        self.assertEqual(tool["tools"][0]["_meta"]["openai/ui"]["entrypoints"], [{"type": "thread"}])
        self.assertEqual(resource["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertIn('method: "tools/call"', resource["contents"][0]["text"])
        self.assertEqual(answer["structuredContent"]["mine"][0]["title"], "Live entry")
        self.assertEqual(answer["structuredContent"]["chatBinding"], "automatic")
        self.assertEqual(answer["structuredContent"]["hostChat"], MINE)
        reading.assert_called_once_with(".", "project", MINE, own_only=True)

    def test_a_host_thread_takes_precedence_and_missing_context_stays_unbound(self):
        with patch.object(codex_pane, "pane", return_value={}) as reading:
            for args, meta, expected in [
                ({"chat": OTHER}, {"threadId": MINE}, MINE),
                ({}, {"x-codex-turn-metadata": json.dumps({"thread_id": OTHER})}, OTHER),
                ({"chat": f"codex://threads/{MINE}?source=copy"}, {}, MINE),
                ({}, {}, ""),
            ]:
                codex_pane.read(".", {"arguments": args, "_meta": meta})
                reading.assert_called_with(".", "all", expected, own_only=True)
            with self.assertRaisesRegex(ValueError, "chat link or chat ID"):
                codex_pane.read(".", {"arguments": {"chat": "http://example.com/"}})

    def test_codex_draws_own_entries_and_the_claude_list_keeps_the_queue_order(self):
        def entry(index, agent):
            return {"id": str(index), "place": index, "session": agent}
        mine, other = entry(3, MINE), entry(1, OTHER)
        all_rows = [other, entry(2, OTHER), mine, *[entry(index, OTHER) for index in range(4, 9)]]
        def sections(rows):
            return [{"kind": "lists", "brief": "1 waiting", "groups": [{"id": "next", "rows": rows}]}]
        desktop = panes.pane_sections(sections(all_rows), sections([mine]), MINE, own_only=True)
        claude = panes.pane_sections(sections(all_rows), sections([mine]), MINE)
        unbound = panes.pane_sections(sections(all_rows), [], "", own_only=True)
        self.assertEqual(desktop["waiting"], [{**mine, "yours": True, "linePlace": 3}])
        self.assertEqual(desktop["mine"], [{**mine, "paneFacts": ["number 3 in line"]}])
        self.assertEqual(unbound["waiting"], [])
        self.assertEqual(claude["waiting"][0], {**other, "yours": False, "linePlace": 1})
        self.assertEqual(claude["waitingRemainder"], "and 2 more")

    def test_the_verdict_keeps_the_reason_apart_from_the_queue_activity(self):
        verdict = {"kind": "verdict", "label": "Stuck", "level": "danger",
                   "text": "iPad can't be reached.", "summary": "Testing 1 entry."}
        pane = panes.pane_sections([verdict], [], MINE, own_only=True)
        self.assertEqual(pane["verdictReason"], "iPad can't be reached.")
        self.assertEqual(pane["verdict"]["summary"], "Testing 1 entry.")
        self.assertIsNone(panes.pane_sections([{**verdict, "level": "ok"}], [], MINE)["verdictReason"])

    def test_only_a_matching_chat_and_repository_receive_the_guest_reference(self):
        def sections(name):
            gate = {"repository": name, "id": "batch", "facts": ["gate"], "environment": {"text": "VM reader #beef"}}
            return [{"kind": "lists", "groups": [{"id": "testing", "gates": [gate]}]}]
        for scope in ("reader", "other"):
            pane = panes.pane_sections(sections("reader"), sections(scope), MINE, own_only=True)
            self.assertEqual("VM reader #beef" in json.dumps(pane), scope == "reader")
        self.assertNotIn("#beef", json.dumps(panes.pane_sections(sections("reader"), [], "", own_only=True)))

    def test_the_round_is_queue_wide_even_without_entries_from_this_chat(self):
        gate = {"title": "Current batch", "state": "waiting", "entries": ["other"], "shows": ["other"]}
        testing = {"id": "testing", "rows": [{"id": "other", "title": "Another entry", "session": OTHER}],
                   "gates": [gate]}
        sections = [{"kind": "lists", "groups": [testing]}]
        for session in (MINE, ""):
            pane = panes.pane_sections(sections, [], session, own_only=True)
            self.assertEqual(pane["roundSummary"], "1 gate · 1 testing")
            self.assertEqual(pane["gates"], [{"title": "Current batch", "state": "waiting"}])
            self.assertEqual(pane["mine"], [])
        pane = panes.pane_sections([{"kind": "lists", "groups": [{**testing, "gates": []}]}], [], MINE, own_only=True)
        self.assertEqual(pane["roundSummary"], "1 testing")
