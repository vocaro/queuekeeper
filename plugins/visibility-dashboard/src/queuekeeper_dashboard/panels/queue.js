(function () {
  "use strict";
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
      nodes.push(link(QK.href(one.repository, "queue", { gate: one.role, round: one.round }), (single ? "" : one.repository + ": ") + (one.waiting || one.name),
        box(rx, y, rw, NODE, one.waiting ? "waiting" : "running"),
        single ? null : svg("circle", { cx: rx + 14, cy: y + 18, r: 4.5, class: "agent " + (hues[one.repository] || "") }),
        text(rx + (single ? 12 : 24), y + 22, fit(single ? one.name : one.repository, single ? 15 : 14), "name"),
        text(rx + rw - 10, y + 22, QK.since(one.began), "sub", "end"),
        text(rx + 12, y + 40, fit([single || one.role === "batch" ? null : one.name, one.lane, one.waiting ? "waiting for a Mac" : one.phase || "running"]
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

  // Every repository's queue at once: their health, the day's numbers, what needs someone, the flow map, and the
  // queue card with every round being tested and every entry in progress and up next, oldest first.
  function everywhere(element, data, context) {
    const h = QK.h, hues = QK.repositoryHues(data.repositories.map(one => one.name));
    const trend = data.trend || {}, hourly = "per hour, last 24 h";
    QK.fill(element,
      h("div", { class: "card hero" },
        QK.section(data.sections, "verdict", context),
        h("div", { class: "numbers" },
          QK.number("In the queues", data.counts.waiting, QK.spark(trend.waiting, { title: "Entries waiting at the end of each hour, last 24 hours" }), "last 24 h"),
          QK.number("Landed today", data.counts.landed, QK.spark(trend.landed, { bars: true, tone: "good", title: "Entries landed each hour, last 24 hours" }), hourly),
          QK.number("Came back today", data.counts.cameBack, QK.spark(trend.cameBack, { bars: true, tone: "danger", floor: 3,
            title: "Entries that came back each hour, last 24 hours" }), hourly),
          QK.number("Testing now", data.counts.testing, null, null),
        )),
      QK.section(data.sections, "attention", context, hues),
      h("div", { class: "card" }, h("h2", null, "Flow", h("span", { class: "muted" }, "Who queued each entry, across every repository")),
        h("div", { class: "flow-map" }, flowMap({
          queues: data.flow.queues, agents: data.flow.agents, macs: data.flow.macs, back: data.flow.back,
          gates: data.rounds.flatMap(round => round.gates.map(gate => ({ ...gate, round: round.name }))),
          landed: data.counts.landed, moving: data.worker }, context, hues))),
      QK.section(data.sections, "queue", context, hues));
  }

QK.panel("queue", {
  render(element, data, context) {
    if (!context.repository) return everywhere(element, data, context);
    const h = QK.h;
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
          h("div", { class: "card" }, h("h2", null, "Details"), QK.facts(detail.facts, context)),
          one.note ? h("div", { class: "card" }, h("h2", null, "Note"), h("p", { class: "wrap" }, one.note)) : null,
          one.why ? h("div", { class: "card" }, h("h2", null, "Outcome"), h("p", { class: "wrap" }, one.why)) : null,
          one.commitList.length ? h("div", { class: "card" }, h("h2", null, "Commits"),
            h("ul", { class: "rows" }, one.commitList.map(commit => h("li", { class: "mono wrap" }, commit)))) : null);
      }
      const one = detail.gate;
      return QK.fill(element, back(),
        h("div", { class: "card hero" }, h("h1", null, one.name), h("p", { class: "mono wrap" }, detail.round)),
        h("div", { class: "card" }, h("h2", null, "Test status"), QK.facts(detail.facts, context)),
        one.stuck ? h("div", { class: "banner warning" }, one.stuck) : null,
        detail.notes.map(note => h("div", { class: "card" }, h("h2", null, note.heading), h("p", null, note.text))),
        h("div", { class: "card" }, h("h2", null, "Entries"), h("ul", { class: "rows entries" },
          QK.entryRows(detail.rows, context))));
    }
    const round = data.round, overview = data.overview;
    QK.fill(element,
      h("div", { class: "card hero" },
        QK.section(data.sections, "verdict", context),
        QK.overview(overview.counts, overview.trend)),
      QK.section(data.sections, "attention", context),
      data.flow ? h("div", { class: "card" }, h("h2", null, "Flow", h("span", { class: "muted" }, "Who queued each entry")),
        h("div", { class: "flow-map" }, flowMap({
          queues: [{ name: context.repository, waiting: data.flow.waiting, testing: data.flow.testing,
            held: !!data.held, worker: data.worker }],
          agents: data.flow.agents.map(one => ({ ...one, queues: [context.repository] })),
          gates: (round ? round.gates : []).map(one => ({ ...one, repository: context.repository, round: round.name })),
          macs: (data.flow.macs || []).map(one => ({ ...one, gates: one.gates.map(role => ({ repository: context.repository, role })) })),
          back: data.flow.back ? { ...data.flow.back, repository: context.repository } : null,
          landed: overview.counts.landed, moving: data.worker && !data.held }, context))) : null,
      QK.section(data.sections, "queue", context));
  },
});
})();
