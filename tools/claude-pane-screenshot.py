#!/usr/bin/env python3
"""Retake the README's picture of the Claude pane: assets/claude-pane.png in the dark theme and
assets/claude-pane-light.png in the light one.

    python3 tools/claude-pane-screenshot.py
    python3 tools/claude-pane-screenshot.py --theme light --out /tmp/shots

The pane's data and drawing are its own: the README's made-up projects (tools/dashboard-screenshots.py, whose
fixtures this loads) are answered as the dashboard's server answers the pane, every repository of SHOWN at once and
the entries of the Claude session two of lumen-ios's entries came from, and the pane's own code
(plugins/visibility-claude-pane/claude-pane) draws them in `claude plugin test`, which hands back the tree it drew
for the desktop app. No Claude app runs here, so the tree's elements are painted by this script, in the desktop
app's manner: a Box with a round border is a rounded frame in its color, a Text in its tone, a Select a menu
button, an Svg the picture the pane drew. The frame is a side panel headed with the pane's title.

The pictures are taken by Google Chrome, headless, at twice the panel's PANEL points. Name another Chromium browser
with --chrome. It needs the `claude` command, as the pane's tests do.

Run it directly on this Mac, not through `qk admit`, for the reasons tools/dashboard-screenshots.py gives: it is
light, it needs this Mac's Chrome and it writes into this checkout."""
import argparse
import html
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHECKOUT / "src/python"))
from queuekeeper.remote import DISPATCHER  # noqa: E402
PANE = CHECKOUT / "plugins/visibility-claude-pane/claude-pane"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PANEL, SCALE = 400, 2
SHOWN = ("lumen-ios", "harbor-mac")
# One cell of the pane's layout (a gap, a margin, a padding of 1), in points.
CELL = 8
STEPS = {"xs": 4, "sm": 6, "md": 8, "lg": 12, "xl": 16}
# The tones a Text or a border names, as Claude draws them in each theme.
THEMES = {
    "dark": {"background": "#262624", "header": "#1f1e1d", "text": "#f5f4ef", "dim": "#9c9a92", "line": "#3d3c38",
             "control": "#30302e", "success": "#4eba65", "warning": "#ffc107", "error": "#ff6b80",
             "suggestion": "#b1b9f9", "inactive": "#9c9a92"},
    "light": {"background": "#ffffff", "header": "#f5f4ef", "text": "#1f1e1d", "dim": "#6b6a65", "line": "#dedcd4",
              "control": "#f5f4ef", "success": "#2c7a39", "warning": "#966c1e", "error": "#ab2b3f",
              "suggestion": "#5769f7", "inactive": "#6b6a65"},
}

TEST = """import { mock, test } from 'claude-code/testing'
import answers from './picture'
test('picture', async ($, on) => {
  const clock = mock.clock(on, { now: answers.now * 1000 })
  mock.env(on, { CLAUDE_CODE_HOST_SESSION_ID: answers.session })
  mock.store(on, { scope: 'all' })
  on('command.register', () => ({ value: { command: 'queue' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  // Answer qk claude-pane read with the same presentation as the live panes.
  on('process.run', (_, e: any) => ({ value: { exitCode: e.argv[0] === 'qk' ? 0 : 128, isStdoutTruncated: false, isStderrTruncated: false, stderr: '',
    stdout: e.argv[0] === 'qk' ? JSON.stringify(answers.reading) : '' } }))
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run({ args: '', origin: { kind: 'human' }, presentation: 'foreground', command: 'queue' } as any)
  await clock.advance(10)
  const ui = await $.ui.mount({ plugin: 'queuekeeper', component: 'Pane', requestId: 'queuekeeper', surface: 'desktop',
    props: { title: 'Queuekeeper', isFocused: true, bodyColumns: 60, placement: 'dock', scroll: { offset: 0, bodyRows: 200 }, view: {} } } as any)
  console.log('PANE-TREE ' + JSON.stringify(await ui.drawn()))
  await ui.unmount()
})
"""


def answers():
    """What the dashboard's server answers the pane from the README's made-up projects, and when."""
    fixtures = runpy.run_path(str(CHECKOUT / "tools/dashboard-screenshots.py"), run_name="fixtures")
    # Two of the four projects, so the picture is no taller than a side panel: lumen-ios, whose entries two are the
    # session's, testing a batch with a round ahead of it, and harbor-mac, idle. The menu still lists all four.
    shown = {name: found for name, found in fixtures["MADE_UP"].items() if name in SHOWN}
    app, session = fixtures["App"](data=shown), fixtures["SESSION"]
    from queuekeeper_sections.panes import pane_sections

    now = fixtures["NOW"]
    reading = pane_sections(app.answer("/all/panel/queue", {})["sections"],
                            app.answer("/all/panel/queue", {"session": session})["sections"], session)
    return {"now": now, "session": session, "reading": {
        **reading, "at": now * 1000, "here": "", "repositories": app.answer("/repositories", {}),
    }}



def drawn(found):
    """The tree the pane draws for the desktop app from found, by the pane's own code in `claude plugin test`."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "pane"
        shutil.copytree(PANE, copy, ignore=shutil.ignore_patterns("*.test.ts", "*.test.tsx", "types", "node_modules"))
        shutil.copytree(PANE / "types", copy / "types")
        (copy / "hooks/picture.ts").write_text("export default " + json.dumps(found) + "\n")
        (copy / "hooks/picture.test.tsx").write_text(TEST)
        ran = subprocess.run(["claude", "plugin", "test", str(copy)], capture_output=True, text=True, timeout=300)
    tree = re.search(r"^PANE-TREE (.*)$", ran.stdout + ran.stderr, re.M)
    if ran.returncode or not tree:
        raise SystemExit(f"claude-pane-screenshot: the pane drew nothing:\n{ran.stdout}{ran.stderr}")
    return json.loads(tree.group(1))


def paint(node):
    """node, an element of the drawn tree, as HTML."""
    if isinstance(node, str): return html.escape(node)
    if not isinstance(node, dict): return ""
    kind, props, inner = node.get("type"), node.get("props", {}), "".join(paint(child) for child in node.get("children") or [])
    if kind == "Box":
        style = [f"flex-direction:{props.get('flexDirection', 'row')}"]
        if props.get("gap"): style.append(f"gap:{props['gap'] * CELL}px")
        if props.get("justifyContent"): style.append(f"justify-content:{props['justifyContent']}")
        if props.get("alignItems"): style.append(f"align-items:{props['alignItems']}")
        # A step is drawn as the desktop app is likely to size it; only the app itself can show it exactly.
        if props.get("marginTop"): style.append(f"margin-top:{STEPS.get(props['marginTop'], props['marginTop'] * CELL if isinstance(props['marginTop'], (int, float)) else CELL)}px")
        if props.get("paddingLeft"): style.append(f"padding-left:{props['paddingLeft'] * CELL}px")
        if "flexShrink" in props: style.append(f"flex-shrink:{props['flexShrink']}")
        if "flexGrow" in props: style.append(f"flex-grow:{props['flexGrow']}")
        if "minWidth" in props: style.append(f"min-width:{props['minWidth']}")
        framed = props.get("borderStyle")
        if framed:
            style.append(f"border-color:var(--{props.get('borderColor', 'line')})")
            style.append(f"padding:6px {props.get('paddingX', 0) * CELL + 2}px")
        return f'<div class="box{" framed" if framed else ""}" style="{";".join(style)}">{inner}</div>'
    if kind == "Text":
        classes = ["text"] + (["dim"] if props.get("dimColor") else []) + (["tabular"] if props.get("tabular") else [])
        weight = "font-weight:600;" if props.get("weight") == "semibold" or props.get("bold") else ""
        color = f"color:var(--{props['color']});" if props.get("color") else ""
        # Every wrap but the default keeps a line on one row and cuts it with an ellipsis, as the app does.
        if props.get("wrap") not in (None, "wrap"): color += "white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;"
        return f'<span class="{" ".join(classes)}" style="{weight}{color}">{inner}</span>'
    if kind == "Button":
        return f'<span class="text button">{html.escape(props.get("label", ""))}</span>'
    if kind == "Link":
        return f'<span class="text link">{html.escape(props.get("label", ""))}</span>'
    if kind == "Select":
        shown = next((one["label"] for one in props.get("options", []) if one["value"] == props.get("value")), "")
        return (f'<span class="select"><span class="dim">{html.escape(props.get("label", ""))}</span>'
                f'<span class="choice">{html.escape(shown)}<span class="caret">⌄</span></span></span>')
    if kind == "Svg":
        size = f"height:{props['height']}px;" if props.get("height") else ""
        width = f"width:{props['width']}px;" if props.get("width") else "width:100%;"
        return f'<div class="svg" style="{size}{width}">{props.get("source", "")}</div>'
    if kind == "Progress":
        return f'<span class="text">{html.escape(str(props.get("label", "")))}</span>'
    return inner


def page(tree, theme):
    colors = "".join(f"--{name}:{value};" for name, value in THEMES[theme].items())
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
:root{{{colors}}}
html,body{{margin:0;background:var(--background);}}
body{{width:{PANEL}px;font:13px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif;color:var(--text);
  -webkit-font-smoothing:antialiased;}}
header{{display:flex;justify-content:space-between;align-items:center;padding:10px 14px;background:var(--header);
  border-bottom:1px solid var(--line);font-weight:600;}}
header .close{{color:var(--dim);font-weight:400;}}
main{{padding:12px 14px 16px;}}
.box{{display:flex;min-width:0;}}
.box[style*="flex-direction:row"]>.text:first-child:not(:only-child){{flex-shrink:0;}}
.box.framed{{border:1px solid;border-radius:8px;}}
.text{{white-space:pre-wrap;overflow-wrap:anywhere;}}
.dim{{color:var(--dim);}}
.tabular{{font-variant-numeric:tabular-nums;}}
.button{{font-weight:600;}}
.link{{color:var(--suggestion);}}
.select{{display:flex;align-items:center;gap:8px;}}
.choice{{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border:1px solid var(--line);border-radius:6px;
  background:var(--control);}}
.caret{{color:var(--dim);position:relative;top:-3px;}}
.svg svg{{display:block;width:100%;height:100%;}}
.svg[style*="width:"]:not([style*="width:100%"]) svg{{width:auto;}}
</style></head><body><header><span>Queuekeeper</span><span class="close">✕</span></header><main>{paint(tree)}</main>
<script>document.body.dataset.height = Math.ceil(document.querySelector('main').getBoundingClientRect().bottom)</script></body></html>"""


def take(chrome, source, target):
    with tempfile.TemporaryDirectory() as folder:
        written = Path(folder) / "pane.html"
        written.write_text(source)
        common = [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--user-data-dir={folder}/profile",
                  f"--force-device-scale-factor={SCALE}"]
        measured = subprocess.run([*common, f"--window-size={PANEL},800", "--dump-dom", written.as_uri()],
                                  capture_output=True, text=True, timeout=120).stdout
        height = re.search(r'data-height="(\d+)"', measured)
        if not height: raise SystemExit("claude-pane-screenshot: the page did not finish drawing")
        target.unlink(missing_ok=True)
        subprocess.run([*common, f"--window-size={PANEL},{height.group(1)}", f"--screenshot={target}", written.as_uri()],
                       capture_output=True, text=True, timeout=120)
    if not target.is_file(): raise SystemExit(f"claude-pane-screenshot: Chrome saved no picture at {target}")
    print(f"claude-pane-screenshot: {target}")


def main(argv):
    parser = argparse.ArgumentParser(prog="claude-pane-screenshot.py", description="Retake the README's picture of "
                                     "the Claude pane, from made-up data.")
    parser.add_argument("--theme", choices=("both", "dark", "light"), default="both")
    parser.add_argument("--out", type=Path, default=CHECKOUT / "assets", metavar="FOLDER")
    parser.add_argument("--chrome", default=CHROME, metavar="PATH", help="the Chromium browser to take it with")
    args = parser.parse_args(argv)
    if os.environ.get(DISPATCHER):
        print(f"claude-pane-screenshot: sent to this Mac by {os.environ[DISPATCHER]}; run python3 "
              "tools/claude-pane-screenshot.py directly there, not through qk admit", file=sys.stderr)
        return 2
    if not Path(args.chrome).is_file():
        print(f"claude-pane-screenshot: no browser at {args.chrome}; name one with --chrome", file=sys.stderr)
        return 2
    if not shutil.which("claude"):
        print("claude-pane-screenshot: no claude command to draw the pane with", file=sys.stderr)
        return 2
    tree = drawn(answers())
    args.out.mkdir(parents=True, exist_ok=True)
    for theme in (("dark", "light") if args.theme == "both" else (args.theme,)):
        take(args.chrome, page(tree, theme), args.out / f"claude-pane{'' if theme == 'dark' else '-light'}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
