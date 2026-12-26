"""The read-only Codex Desktop conversation tab, served over MCP stdio."""
import json
from pathlib import Path
import sys
from uuid import UUID

from queuekeeper_sections.panes import pane

URI = "ui://queuekeeper/queue.html"
MIME = "text/html;profile=mcp-app"
TITLE = "Queuekeeper"
RESOURCE = {"uri": URI, "mimeType": MIME, "name": TITLE}
TOOL = {
    "name": "show_queue",
    "title": TITLE,
    "description": "Read live Queuekeeper status and the entries belonging to this Codex chat.",
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    "inputSchema": {"type": "object", "properties": {
        "scope": {"type": "string", "description": "Queuekeeper repository name, or all."},
        "chat": {"type": "string", "description": "Optional Codex chat ID or codex://threads/ link."},
    }, "additionalProperties": False},
    "_meta": {
        "ui": {"resourceUri": URI, "visibility": ["app"]},
        "openai/outputTemplate": URI,
        "openai/ui": {"entrypoints": [{"type": "thread"}]},
    },
}


def chat_id(value):
    """Accept a Codex UUID or the app's Copy link format."""
    if not isinstance(value, str): return ""
    clean = value.strip().removeprefix("codex://threads/").split("?", 1)[0].rstrip("/")
    try:
        return str(UUID(clean))
    except ValueError:
        return ""


def read(project, params):
    args = params.get("arguments") or {}
    meta = params.get("_meta") or {}
    if not isinstance(args, dict) or not isinstance(meta, dict):
        raise ValueError("Expected tool arguments and metadata objects.")
    turn = meta.get("x-codex-turn-metadata")
    if isinstance(turn, str):
        try: turn = json.loads(turn)
        except ValueError: turn = {}
    host = chat_id(meta.get("threadId")) or (chat_id(turn.get("thread_id") or turn.get("threadId")) if isinstance(turn, dict) else "")
    manual = chat_id(args.get("chat"))
    if not host and args.get("chat") and not manual: raise ValueError("Enter a Codex chat link or chat ID.")
    session = host or manual
    scope = args.get("scope", "all")
    if not isinstance(scope, str): raise ValueError("Choose a Queuekeeper repository or All repositories.")
    result = pane(project, scope, session, own_only=True)
    if host:
        result["hostChat"] = host
    return {"content": [{"type": "text", "text": "Queuekeeper reading."}],
            "structuredContent": {**result, "chatBinding": "automatic" if host else "manual" if manual else ""}}


def dispatch(project, method, params):
    match method:
        case "initialize":
            supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            version = params.get("protocolVersion")
            return {"protocolVersion": version if version in supported else supported[-1],
                    "serverInfo": {"name": "queuekeeper-pane", "version": "0.1.0"},
                    "capabilities": {"tools": {}, "resources": {}}}
        case "ping":
            return {}
        case "tools/list":
            return {"tools": [TOOL]}
        case "resources/list":
            return {"resources": [RESOURCE]}
        case "resources/templates/list":
            return {"resourceTemplates": []}
        case "resources/read" if params.get("uri") == URI:
            assets = Path(__file__).with_name("static")
            html = (assets / "codex-pane.html").read_text().replace("/* pane script */", (assets / "codex-pane.js").read_text())
            return {"contents": [{**RESOURCE, "text": html}]}
        case "tools/call" if params.get("name") == TOOL["name"]:
            try:
                return read(project, params)
            except (OSError, ValueError, RuntimeError) as error:
                return {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        case "tools/call" | "resources/read":
            raise ValueError("Unknown Queuekeeper tool or resource.")
    raise LookupError("Method not found.")


def serve(project, source=None, output=None):
    if source is None: source = sys.stdin
    if output is None: output = sys.stdout
    for line in source:
        try:
            request = json.loads(line)
        except ValueError:
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error."}}), file=output, flush=True)
            continue
        if not isinstance(request, dict) or "id" not in request: continue
        response = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            params = request.get("params") or {}
            if not isinstance(params, dict): raise ValueError("Expected a parameter object.")
            response["result"] = dispatch(project, request.get("method"), params)
        except (ValueError, LookupError) as error:
            response["error"] = {"code": -32601 if isinstance(error, LookupError) else -32602, "message": str(error)}
        print(json.dumps(response), file=output, flush=True)
    return 0
