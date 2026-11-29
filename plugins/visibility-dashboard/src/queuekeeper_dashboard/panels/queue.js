(function () {
  "use strict";
  const roleName = role => ({ batch: "Current batch", stacked: "Testing ahead" }[role] || role);
  const hueOf = name => "p" + (1 + [...name].reduce((sum, letter) => (sum * 31 + letter.charCodeAt(0)) % 9973, 7) % QK.HUES);
  const key = gate => gate.repository + "\n" + gate.role;

  // The flow map: who has entries in the queues (queue.py's agent), then the queues, the rounds' gates, the Macs they
  // run on and main. model is {queues, agents, gates, macs, back, landed, moving}: a queue for each repository shown,
  // each agent with the queues it has entries in, each gate and each Mac's gates with their repository. With one
  // queue it is a column of its own; with more, a node for each, in its repository's hue (hues). Dots travel the
  // edges while a worker runs; the last entry to come back within the hour draws a dashed arc back to whoever sent
  // it. Its colors are app.css's, by class.
  function flowMap(model, context, hues) {
    const svg = QK.svg, W = 900, PITCH = 62, NODE = 50, TOP = 28, moving = model.moving;
    const X = { agents: [0, 168], queue: [214, 136], round: [396, 176], farm: [618, 176], main: [840, 60] };
    const back = model.back, macs = model.macs || [], single = model.queues.length === 1;
    // Each column follows the one to its right, so the lines between them run level rather than crossing: the rounds
    // in the order of the Macs they run on (one waiting for a Mac last), and the queues in the order of their rounds.
    const macOf = gate => { const at = macs.findIndex(mac => (mac.gates || []).some(one => key(one) === key(gate))); return at < 0 ? macs.length : at; };
    const gates = model.gates.map((gate, index) => [gate, index]).sort(([a, i], [b, j]) => macOf(a) - macOf(b) || i - j).map(([gate]) => gate);
    const roundOf = one => { const at = gates.findIndex(gate => gate.repository === one.name); return at < 0 ? gates.length : at; };
    // With more than one queue, those with nothing in them and no gate share one node.
    const busy = one => single || one.waiting || one.testing || one.held || gates.some(gate => gate.repository === one.name);
    const quiet = model.queues.filter(one => !busy(one));
    const queues = model.queues.filter(busy).map((one, index) => [one, index]).sort(([a, i], [b, j]) => roundOf(a) - roundOf(b) || i - j).map(([one]) => one);
    if (quiet.length) queues.push({ name: QK.count(quiet.length, "idle queue"), quiet: quiet.map(one => one.name), waiting: 0, testing: 0 });
    const agents = model.agents.slice();
    if (back && !agents.some(one => one.name === back.agent)) agents.push({ name: back.agent, waiting: 0, testing: 0, back: true, queues: [] });
    const rows = Math.max(2, agents.length, gates.length, macs.length, single ? 0 : queues.length), body = rows * PITCH - (PITCH - NODE);
    const height = TOP + body + (back ? 30 : 8), first = count => TOP + (body - (count * PITCH - (PITCH - NODE))) / 2;
    const fit = (value, most) => (value = String(value || "")).length > most ? value.slice(0, most - 1) + "…" : value;
    const text = (x, y, value, kind, anchor) => svg("text", { x, y, class: kind || null, "text-anchor": anchor || null }, value);
    const box = (x, y, width, tall, kind) => svg("rect", { x, y, width, height: tall, rx: 8, class: "node " + (kind || "") });
    const link = (href, tip, ...children) => svg("a", { href }, svg("title", null, tip), ...children);
    const edges = [], dots = [], nodes = [];
    function edge(x1, y1, x2, y2, kind, live) {
      const middle = (x1 + x2) / 2, name = "flow-edge-" + (edges.length + 1), seconds = 1.6 + edges.length % 3 * 0.4;
      edges.push(svg("path", { id: name, class: "edge " + kind + (live ? " live" : ""), d: `M${x1} ${y1} C ${middle} ${y1}, ${middle} ${y2}, ${x2} ${y2}` }));
      // Each draw starts its dots where the wall clock puts them, so the page's redraw every two seconds does not jolt them.
      if (live) dots.push(svg("circle", { class: "moving " + kind, r: 3.5 }, svg("animateMotion", { dur: seconds + "s",
        begin: -(Date.now() / 1000 % seconds).toFixed(2) + "s", repeatCount: "indefinite" }, svg("mpath", { href: "#" + name }))));
    }
    nodes.push([["AGENTS", "agents"], [single ? "QUEUE" : "QUEUES", "queue"], [single ? "ROUND" : "ROUNDS", "round"], ["FARM", "farm"], ["MAIN", "main"]]
      .map(([title, column]) => text(X[column][0], 12, title, "head")));
    const [qx, qw] = X.queue, [ax, aw] = X.agents, [rx, rw] = X.round, [fx, fw] = X.farm, [mx, mw] = X.main;
    // The queues: one as a column, or a node for each repository
    const queueY = {}, queueOf = {};
    queues.forEach(one => { queueOf[one.name] = one; });
    if (single) {
      const one = queues[0], y = TOP + body / 2;
      queueY[one.name] = y;
      nodes.push(box(qx, TOP, qw, body, one.held ? "held" : ""),
        text(qx + qw / 2, y - 4, one.waiting, "big", "middle"), text(qx + qw / 2, y + 14, "waiting", "sub", "middle"),
        one.held ? text(qx + qw / 2, y + 32, "held", "sub danger", "middle")
          : one.testing ? text(qx + qw / 2, y + 32, one.testing + " in the round", "sub", "middle") : null);
    } else queues.forEach((one, index) => {
      const y = first(queues.length) + index * PITCH;
      queueY[one.name] = y + NODE / 2;
      if (one.quiet) return nodes.push(svg("g", null, svg("title", null, one.quiet.join(", ")), box(qx, y, qw, NODE, "idle"),
        text(qx + 12, y + 22, one.name, "name"), text(qx + 12, y + 40, "nothing waiting", "sub")));
      const said = one.held ? "held" : !one.worker && one.waiting ? one.waiting + " waiting, no worker"
        : [one.waiting + " waiting", one.testing ? one.testing + " testing" : null].filter(Boolean).join(" · ");
      nodes.push(link(QK.href(one.name, "queue"), "Only " + one.name, box(qx, y, qw, NODE, one.held ? "held" : one.testing ? "running" : ""),
        svg("circle", { cx: qx + 14, cy: y + 18, r: 4.5, class: "agent " + (hues[one.name] || "") }),
        text(qx + 24, y + 22, fit(one.name, 14), "name"),
        text(qx + 12, y + 40, fit(said, 20), "sub" + (one.held || (!one.worker && one.waiting) ? " danger" : ""))));
    });
    // Agents, each with an edge to every queue it has entries in
    if (!agents.length) nodes.push(box(ax, first(1), aw, NODE, "idle"), text(ax + 12, first(1) + 30, "Nobody has an entry waiting", "sub"));
    agents.forEach((one, index) => {
      const y = first(agents.length) + index * PITCH, kind = one.back ? "danger" : one.more || one.name === "Person" ? "" : hueOf(one.name);
      const said = one.back ? (back.state === "conflict" ? "conflicted " : "came back ") + QK.ago(back.settled)
        : [one.testing ? one.testing + " testing" : null, one.waiting ? one.waiting + " waiting" : null].filter(Boolean).join(" · ");
      const drawn = [box(ax, y, aw, NODE, one.back ? "back" : ""), svg("circle", { cx: ax + 16, cy: y + 18, r: 5, class: "agent " + kind }),
        text(ax + 28, y + 22, fit(one.name, 19), "name"), text(ax + 12, y + 40, said, "sub" + (one.back ? " danger" : ""))];
      nodes.push(one.back ? link(QK.href(back.repository, "queue", { entry: back.id }), back.subject || back.id, drawn) : drawn);
      if (!one.back) (one.queues || []).filter(name => name in queueY).forEach(name =>
        edge(ax + aw, y + NODE / 2, qx, queueY[name], "submit " + kind, moving && queueOf[name].worker && !queueOf[name].held));
    });
    // The rounds' gates
    const gateY = {};
    if (!gates.length) nodes.push(box(rx, first(1), rw, NODE, "idle"), text(rx + 12, first(1) + 22, "No round", "name"),
      text(rx + 12, first(1) + 40, queues.some(one => one.worker) ? "starts when one arrives" : "no worker", "sub"));
    gates.forEach((one, index) => {
      const y = gateY[key(one)] = first(gates.length) + index * PITCH;
      nodes.push(link(QK.href(one.repository, "queue", { gate: one.role, round: one.round }), (single ? "" : one.repository + ": ") + (one.waiting || roleName(one.role)),
        box(rx, y, rw, NODE, one.waiting ? "waiting" : "running"),
        single ? null : svg("circle", { cx: rx + 14, cy: y + 18, r: 4.5, class: "agent " + (hues[one.repository] || "") }),
        text(rx + (single ? 12 : 24), y + 22, fit(single ? roleName(one.role) : one.repository, single ? 15 : 14), "name"),
        text(rx + rw - 10, y + 22, QK.since(one.began), "sub", "end"),
        text(rx + 12, y + 40, fit([single || one.role === "batch" ? null : roleName(one.role), one.lane, one.waiting ? "waiting for a Mac" : one.phase || "running"]
          .filter(Boolean).join(" · "), 26), "sub" + (one.waiting ? " warning" : ""))));
      if (one.repository in queueY) edge(qx + qw, queueY[one.repository], rx, y + NODE / 2, "test", moving && !one.waiting);
    });
    // The Macs, each with a cell for every slot it can open
    if (!macs.length) nodes.push(box(fx, first(1), fw, NODE, "idle"), text(fx + 12, first(1) + 30, "The farm is not read yet", "sub"));
    macs.forEach((one, index) => {
      const y = first(macs.length) + index * PITCH, read = one.state === "observed", most = Math.min(12, one.most || 0);
      const cells = read ? Array.from({ length: most }, (_, cell) => svg("rect", { x: fx + 12 + cell * 13, y: y + 30, width: 10, height: 10,
        rx: 2.5, class: "cell" + (cell < one.used ? " held" : "") })) : [text(fx + 12, y + 40, one.state, "sub warning")];
      nodes.push(link(QK.href(context.repository, "farm"), one.name, box(fx, y, fw, NODE, one.gates.length ? "running" : ""),
        text(fx + 12, y + 20, fit(String(one.name).split(" (")[0], 16), "name"),
        read ? text(fx + fw - 10, y + 20, one.used + " of " + one.most, "sub", "end") : null, cells));
      one.gates.filter(gate => key(gate) in gateY).forEach(gate => edge(rx + rw, gateY[key(gate)] + NODE / 2, fx, y + NODE / 2, "test",
        moving && !gates.find(found => key(found) === key(gate)).waiting));
    });
    // Main, where what passes lands
    const mainY = TOP + body / 2 - 35;
    nodes.push(link(QK.href(context.repository, "activity"), "Landed today", box(mx, mainY, mw, 70, "main"),
      text(mx + mw / 2, mainY + 18, "main", "name good", "middle"), text(mx + mw / 2, mainY + 46, model.landed, "big small", "middle"),
      text(mx + mw / 2, mainY + 62, "landed", "sub", "middle")));
    edge(macs.length ? fx + fw : rx + rw, TOP + body / 2, mx, TOP + body / 2, "land", false);
    // What came back, as an arc from the rounds to whoever sent it
    if (back) {
      // It leaves the foot of the rounds' lowest node, which may stand above the foot of a taller column, runs level
      // below the foot of every column, and rises in the gap between the agents and the queues to the side of the
      // agent's node, so it passes behind no other, the idle queues' node included (#236).
      const index = agents.findIndex(one => one.name === back.agent), shown = Math.max(1, gates.length), low = TOP + body + 14;
      const from = [rx + rw / 2, first(shown) + shown * PITCH - (PITCH - NODE)], to = [ax + aw, first(agents.length) + index * PITCH + NODE - 10];
      const rise = to[0] + (qx - to[0]) / 2;
      // The map is an overview, so the arc says nothing of what came back; Needs attention says what and why.
      edges.push(svg("path", { class: "edge back", d: `M${from[0]} ${from[1]} C ${from[0]} ${low}, ${from[0]} ${low}, ${from[0] - 30} ${low}`
        + ` H ${qx} C ${rise} ${low}, ${rise} ${to[1]}, ${to[0]} ${to[1]}` }));
    }
    return svg("svg", { viewBox: `0 0 ${W} ${height}`, role: "group", "aria-label": "Agents' entries flow through the queue"
      + (single ? "" : "s") + " and the gates on the farm's Macs to main" }, edges, dots, nodes);
  }

  // A gate being tested as one row of the Testing list: its repository where every one is shown, what it runs and
  // where, the entries in it, and for the gate lane a slim bar of how far it has gone against that lane's last passing
  // runs in its repository, median their median, amber once past it. Each entry's id is its title, shown on hover.
  function roundRow(found, median, round, entries, context, hue) {
    const h = QK.h, repository = found.repository || context.repository;
    const seconds = typeof found.began === "number" ? Date.now() / 1000 - found.began : null;
    const timed = found.lane === "gate" && median && seconds !== null && !found.waiting, over = timed && seconds > median;
    const what = [found.role === "batch" && hue ? null : roleName(found.role), found.lane,
      found.waiting ? "waiting for a Mac" : found.phase || null, found.waiting ? null : found.mac].filter(Boolean).join(" · ");
    return h("li", { class: "round" + (found.waiting ? " waiting" : "") },
      h("span", { class: "pill " + (found.waiting ? "queued" : "testing") }, found.waiting ? "waiting" : "testing"),
      h("div", { class: "what" },
        h("div", { class: "round-head" }, hue ? QK.tag(found.repository, hue) : null,
          h("a", { class: "sub ellipsis", href: QK.href(repository, "queue", { gate: found.role, round }) }, what)),
        entries.map(entry => h("a", { class: "entry-title ellipsis", title: entry.id,
          href: QK.href(repository, "queue", { entry: entry.id }) }, entry.subject || entry.id)),
        timed ? h("div", { class: "bar", title: QK.span(seconds) + " so far; the last passing runs' median is " + QK.span(median) },
          h("i", { class: over ? "over" : null, width: Math.round(Math.min(100, Math.max(2, 100 * seconds / median))) + "%" })) : null),
      h("span", { class: "muted nowrap" + (over ? " warning" : "") }, QK.since(found.began),
        over ? " · over usual" : ""));
  }

  // The Flow map, folded away unless opened: it says again what the Testing list says, as a picture. Opening it is
  // remembered in this browser, and ?flow=open opens it, as the README's picture of the tab does.
  function flowCard(map, said, context) {
    const h = QK.h, KEY = "queuekeeper.flow";
    let open = context.query && context.query.flow === "open";
    try { open = open || localStorage.getItem(KEY) === "open"; } catch (error) { /* no storage: folded */ }
    const element = h("details", { class: "card flow", open }, h("summary", null, h("h2", null, h("span", { class: "fold" }, "Flow"), h("span", { class: "muted" }, said))),
      h("div", { class: "flow-map" }, map));
    element.addEventListener("toggle", () => { try { localStorage.setItem(KEY, element.open ? "open" : "closed"); } catch (error) { /* kept for this view only */ } });
    return element;
  }

  // Whether the queues are healthy, as `qk queue health` says it, then what they are doing, the forecast and the
  // signs. began is when the earliest running gate began, for the forecast's bar; tab is where a sign goes.
  // What is open and needs someone, at the top of the tab: holds, stuck gates, no worker, entries that came back and
  // have not been queued again, flaky tests with their issues, and the other tabs' warnings, as the Farm's. Each row
  // says what, where and when, and links to what acts on it: the entry, its log, the issue or the tab.
  function attention(items, lines, context, hues) {
    const h = QK.h, all = !context.repository, GLYPH = { danger: "✕", warning: "!", notice: "≈" };
    const rows = [...items, ...lines.map(line => ({ level: line.level, title: line.title, text: line.text, at: line.at,
      panel: line.panel, repository: line.repository }))];
    if (!rows.length) return null;
    const where = one => one.repository || context.repository;
    // The full reason, behind a toggle that stays open across the page's redraw every two seconds.
    const opened = context.state.why || (context.state.why = new Set());
    function why(one) {
      const key = (one.repository || "") + "\n" + (one.entry || one.text);
      const element = h("details", { open: opened.has(key) }, h("summary", null, "Why"), h("p", { class: "wrap" }, one.detail));
      element.addEventListener("toggle", () => { if (element.open) opened.add(key); else opened.delete(key); });
      return element;
    }
    return h("section", { class: "card attention", "aria-label": "Needs attention" },
      h("h2", null, "Needs attention", h("span", { class: "muted" }, QK.count(rows.length, "item"))),
      h("ul", { class: "rows needs" }, rows.map(one => h("li", { class: one.level },
        h("span", { class: "glyph", "aria-hidden": "true" }, GLYPH[one.level] || "!"),
        h("div", { class: "what" },
          h("div", { class: "head" }, h("b", null, one.title), all && one.repository ? QK.tag(one.repository, hues && hues[one.repository]) : null,
            typeof one.at === "number" ? h("span", { class: "sub" }, QK.ago(one.at)) : null),
          h("div", { class: "text ellipsis", title: one.text }, one.text),
          one.reason ? h("div", { class: "reason sub" }, one.reason,
            one.detail && one.detail !== one.reason ? why(one) : null) : null),
        h("span", { class: "acts" },
          one.entry ? h("a", { href: QK.href(where(one), "queue", { entry: one.entry }) }, "Entry") : null,
          one.log ? h("a", { href: QK.logHref(context, where(one), one.log) }, "Log") : null,
          one.issue ? h("a", { href: one.issue, target: "_blank", rel: "noopener" }, one.issue.replace(/^.*\/issues\//, "Issue ")) : null,
          one.panel ? h("a", { href: QK.href(all ? null : context.repository, one.panel) }, "Open") : null)))));
  }

  // The queue in one card, front to back: each gate being tested as a row with the entries in it (roundRow), any
  // entry being tested that no gate names, then what waits, in the order it is taken, each in its own repository's
  // queue where every one is shown.
  function queueCard(rounds, active, pending, context, hues) {
    const h = QK.h, all = !context.repository, byId = {}, shown = new Set();
    active.forEach(one => { byId[(one.repository || "") + "\n" + one.id] = one; });
    const rows = rounds.flatMap(round => round.gates.map(gate => {
      const entries = (gate.entries || []).map(id => byId[(all ? round.repository : "") + "\n" + id]).filter(one => one && !shown.has(one));
      entries.forEach(one => shown.add(one));
      return roundRow(gate, round.medianGateSeconds, round.name, entries, context, all ? hues[round.repository] || "other" : null);
    }));
    const rest = active.filter(one => !shown.has(one));
    return h("div", { class: "card queue" },
      h("h2", null, "Queue", h("span", { class: "muted" }, QK.count(active.length, "testing", "testing") + " · " + pending.length + " waiting")),
      h("h3", { class: "label" }, "Testing"),
      rounds.filter(round => round.bisect).map(round => h("p", { class: "sub" }, (all ? round.repository + ": " : "") + "bisecting "
        + QK.count(round.bisect.suspects || 0, "entry", "entries") + ": older half " + (round.bisect.older || 0) + ", newer half "
        + (round.bisect.newer || "waiting for the older"))),
      rows.length || rest.length ? h("ul", { class: "rows entries rounds" }, rows,
        rest.map(found => QK.entry(found, context, { compact: true, terse: true, hues })))
        : h("p", { class: "sub" }, "Nothing is being tested."),
      h("h3", { class: "label" }, "Up next", h("span", { class: "muted" }, all ? " · oldest first, each in its own repository's queue" : " · in the order it is taken")),
      pending.length ? h("ol", { class: "rows entries next" }, pending.map(found => QK.entry(found, context, { compact: true, terse: true, hues })))
        : h("p", { class: "sub" }, "Nothing is waiting for a round."));
  }

  const notable = sign => !["ok", "idle"].includes(sign.level);

  function verdict(found, said, began, context) {
    const h = QK.h, glyph = { ok: "✓", warning: "!", danger: "✕", unknown: "?", idle: "–" };
    const clock = at => new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    const now = Date.now() / 1000, cast = found.forecast;
    const share = cast && began && cast.clearsAt > began ? Math.min(100, Math.max(2, 100 * (now - began) / (cast.clearsAt - began))) : null;
    return [
      h("div", { class: "status" },
        h("span", { class: "chip " + found.level }, h("span", { class: "dot" }), found.label),
        h("span", { class: "sub wrap" }, said)),
      h("p", { class: "verdict wrap" }, found.sentence),
      cast ? h("div", { class: "forecast" },
        h("span", { class: "sub" }, "Forecast"),
        h("div", { class: "bar" }, share === null ? null : h("i", { class: found.level === "warning" ? "over" : null, width: Math.round(share) + "%" })),
        h("span", { class: "sub" }, (found.level === "warning" ? "Clears around " : "Clears about ") + clock(cast.clearsAt))) : null,
      // A sign that says all is well adds nothing to the verdict, so only the others are shown.
      found.signs.some(notable) ? h("div", { class: "signs" }, found.signs.filter(notable).map(one =>
        h("a", { class: "sign " + one.level, href: QK.href(context.repository, one.panel), title: one.text },
          h("span", { class: "glyph", "aria-label": one.level }, glyph[one.level]),
          h("b", null, one.title), h("span", { class: "sub" }, one.short || one.text)))) : null,
    ];
  }

  // Every repository's queue at once: their health, what needs someone, the flow map folded away, and the queue card with every round being tested and every entry in progress and up next, oldest first.
  function everywhere(element, data, context) {
    const h = QK.h, hues = QK.repositoryHues(data.repositories.map(one => one.name)), rows = data.repositories;
    const began = data.rounds.flatMap(round => round.gates).map(gate => gate.began).filter(at => typeof at === "number");
    const said = [QK.count(rows.length, "repository", "repositories"), data.counts.testing ? data.counts.testing + " testing" : null,
      data.counts.waiting + " in the queues"].filter(Boolean).join(" · ");
    QK.fill(element,
      h("div", { class: "card hero" },
        data.health ? verdict(data.health, said, began.length ? Math.min(...began) : null, context) : h("h1", null, said)),
      attention(data.attention || [], data.lines.filter(line => line.panel !== "queue"), context, hues),
      flowCard(flowMap({
        queues: data.flow.queues, agents: data.flow.agents, macs: data.flow.macs, back: data.flow.back,
        gates: data.rounds.flatMap(round => round.gates.map(gate => ({ ...gate, round: round.name }))),
        landed: data.counts.landed, moving: data.worker }, context, hues), "Who queued each entry, across every repository", context),
      queueCard(data.rounds, data.active, data.pending, context, hues));
  }

QK.panel("queue", {
  render(element, data, context) {
    if (!context.repository) return everywhere(element, data, context);
    const h = QK.h, log = name => name ? h("a", { href: QK.href(context.repository, "logs", { name }) }, "log") : null;
    const facts = rows => h("dl", { class: "facts" }, rows.filter(([, value]) => value !== null && value !== undefined && value !== "")
      .flatMap(([label, value]) => [h("dt", { class: "muted" }, label), h("dd", { class: "wrap" }, value)]));
    const back = () => h("p", null, h("a", { href: QK.href(context.repository, "queue") }, "‹ Back to Queue"));
    if (data.detail) {
      const detail = data.detail;
      if (detail.kind === "missing") return QK.fill(element, back(),
        h("div", { class: "card" }, h("h2", null, "Details unavailable"),
          h("p", null, "This entry could not be found, or this test round has finished."), h("p", { class: "mono wrap" }, detail.id)));
      if (detail.kind === "entry") {
        const one = detail.entry;
        return QK.fill(element, back(),
          h("div", { class: "card hero" }, h("h1", { class: "wrap" }, one.subject || "Queue entry"),
            h("p", { class: "mono wrap" }, one.id)),
          h("div", { class: "card" }, h("h2", null, "Details"), facts([
            ["Status", one.state], ["Branch", one.branch], ["Submitted", QK.clock(one.submitted)],
            ["Settled", QK.clock(one.settled)], ["Commits", one.commits], ["Tip", one.tip], ["Base", one.base],
            ["Landed as", one.landedAs], ["Priority", one.front ? "Front of the queue" : null],
            ["Checks", one.noGate ? "Gate bypass requested" : one.ungated ? "Landed ungated" : null],
            ["Flaky tests", one.flakes], ["Output", log(one.log)]])),
          one.note ? h("div", { class: "card" }, h("h2", null, "Note"), h("p", { class: "wrap" }, one.note)) : null,
          one.why ? h("div", { class: "card" }, h("h2", null, "Outcome"), h("p", { class: "wrap" }, one.why)) : null,
          one.commitList.length ? h("div", { class: "card" }, h("h2", null, "Commits"),
            h("ul", { class: "rows" }, one.commitList.map(commit => h("li", { class: "mono wrap" }, commit)))) : null);
      }
      const one = detail.gate;
      return QK.fill(element, back(),
        h("div", { class: "card hero" }, h("h1", null, roleName(one.role)), h("p", { class: "mono wrap" }, detail.round)),
        h("div", { class: "card" }, h("h2", null, "Test status"), facts([
          ["Status", one.waiting ? "Waiting" : "Running"], ["Lane", one.lane], ["Mac", one.mac],
          ["Elapsed", QK.since(one.began)], ["Phase", one.phase],
          ["Waiting for", one.waiting], ["Waiting since", QK.clock(one.waitingSince)], ["Output", log(one.log)]])),
        one.stuck ? h("div", { class: "banner warning" }, one.stuck) : null,
        one.role === "stacked" ? h("div", { class: "card" }, h("h2", null, "Testing ahead"),
          h("p", null, "New arrivals are tested on top of the current batch. They can land after that batch lands; if its result changes, they are tested again.")) : null,
        h("div", { class: "card" }, h("h2", null, "Entries"), h("ul", { class: "rows entries" },
          detail.entries.map(entry => QK.entry(entry, context, { compact: true })))));
    }
    const round = data.round, overview = data.overview;
    const activeIds = new Set((round ? round.entries : []).concat(round ? round.gates.flatMap(gate => gate.entries || []) : []));
    const active = data.waiting.filter(entry => activeIds.has(entry.id) || ["testing", "passed"].includes(entry.state));
    const pending = data.waiting.filter(entry => !active.includes(entry));
    const began = round ? round.gates.filter(one => typeof one.began === "number").map(one => one.began) : [];
    const health = found => verdict(found, overview.headline + ". " + overview.detail, began.length ? Math.min(...began) : null, context);
    QK.fill(element,
      h("div", { class: "card hero" },
        data.health ? health(data.health) : [
          h("h1", null, h("span", { class: "dot " + overview.level }), overview.headline),
          h("p", { class: "wrap" }, overview.detail)]),
      attention(data.attention || [], overview.lines.filter(line => line.panel !== "queue" && ["danger", "warning"].includes(line.level)), context, null),
      data.flow ? flowCard(flowMap({
          queues: [{ name: context.repository, waiting: pending.length, testing: round && round.gates.length ? round.entries.length : 0,
            held: !!data.held, worker: data.worker }],
          agents: data.flow.agents.map(one => ({ ...one, queues: [context.repository] })),
          gates: (round ? round.gates : []).map(one => ({ ...one, repository: context.repository, round: round.name })),
          macs: (data.flow.macs || []).map(one => ({ ...one, gates: one.gates.map(role => ({ repository: context.repository, role })) })),
          back: data.flow.back ? { ...data.flow.back, repository: context.repository } : null,
          landed: overview.counts.landed, moving: data.worker && !data.held }, context), "Who queued each entry", context) : null,
      queueCard(round ? [{ ...round, medianGateSeconds: data.overview.trend && data.overview.trend.medianGateSeconds }] : [], active, pending, context, {}));
  },
});
})();
