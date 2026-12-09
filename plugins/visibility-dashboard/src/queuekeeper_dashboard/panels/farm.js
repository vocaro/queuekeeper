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

QK.panel("farm", {
  render(element, data, context) {
    const h = QK.h;
    if (data.admission) {
      const one = data.admission, origin = one.origin || {};
      const elapsed = one.state === "waiting" ? one.waitedSeconds : one.heldSeconds;
      const kind = one.kind || (one.exclusive ? "exclusive" : one.wholeHost ? "wholeHost" : null);
      const facts = [["Host", one.host], ["Status", one.state === "waiting" ? "Waiting" : "Running"],
        ["Elapsed", typeof elapsed === "number" ? QK.span(elapsed) : null],
        ["Admission", { ordinary: "Shared", wholeHost: "Whole host", exclusive: "Exclusive" }[kind]],
        ["Process", one.process], ["Process ID", one.pid], ["Priority position", one.position],
        ["Slots", Array.isArray(one.slots) ? one.slots.join(", ") : null],
        ["CPU", typeof one.cpuPercent === "number" ? one.cpuPercent.toFixed(1) + "%" : null],
        ["Repository", origin.repository], ["Branch", origin.branch], ["Worktree", origin.worktree],
        ["Session", origin.session], ["Origin Mac", origin.mac]];
      return QK.fill(element,
        h("p", null, h("a", { href: QK.href(context.repository, "farm") }, "‹ Back to Farm")),
        h("div", { class: "card hero" }, h("h1", null, "Admission details"), h("p", { class: "mono wrap" }, one.id)),
        one.state === "missing" ? h("div", { class: "card" },
          h("p", null, "This request is no longer in the latest farm reading. It may have finished, withdrawn, or moved to another Mac.")) : [
          h("div", { class: "card" }, h("h2", null, "Recorded label"), h("pre", { class: "log" }, one.label || "Unnamed work")),
          one.state === "waiting" ? h("div", { class: "card" }, h("h2", null, "Why it is waiting"),
            h("p", { class: "wrap" }, one.reason || "No wait reason was recorded."),
            one.stale ? h("p", { class: "sub warning" }, "This observation is stale"
              + (typeof one.sampledSeconds === "number" ? ": recorded " + QK.span(one.sampledSeconds) + " ago." : ".")) : null,
            one.away ? h("p", { class: "sub" }, "The request is away; its queue place is retained.") : null) : null,
          one.stranded ? h("div", { class: "banner warning" }, "This admission is stranded and remains counted until recovered.") : null,
          h("div", { class: "card" }, h("h2", null, "Details"), h("dl", { class: "facts" },
            facts.filter(([, value]) => value !== null && value !== undefined && value !== "").flatMap(([label, value]) =>
              [h("dt", { class: "muted" }, label), h("dd", { class: "wrap" }, value)]))),
        ]);
    }
    // One hue per project across the page, from the slots held now and the queues in the flow map.
    const hues = QK.repositoryHues([...(data.hosts || []).flatMap(found => [...(found.cells || []).map(cell => cell.project),
      ...found.holders.map(one => one.project), ...found.waiters.map(one => one.project)]),
      ...(data.flow ? data.flow.queues.map(one => one.name) : [])]);
    const hue = project => project ? hues[project] || "other" : "other";
    // Why a request waits: its first reason, then the rest (its other reasons, the limit and where it is set) behind
    // a Why toggle that stays open across the page's redraw. The row is a link, so the toggle does not follow it.
    const opened = context.state.why || (context.state.why = new Set());
    function waitingWhy(one) {
      const first = one.reason.split(/;\s+(?:and\s+)?/)[0].replace(/\s*\([^()]*\)\s*$/, "");
      const short = "Waiting: " + first.charAt(0).toUpperCase() + first.slice(1);
      if (first === one.reason) return h("span", { class: "sub wrap warning work-why" }, short);
      const key = one.id || one.label, rest = h("span", { class: "work-why-rest wrap", hidden: !opened.has(key) }, one.reason);
      const toggle = h("button", { type: "button", class: "why-toggle", "aria-expanded": String(opened.has(key)), onclick: event => {
        event.preventDefault();
        event.stopPropagation();
        if (opened.has(key)) opened.delete(key); else opened.add(key);
        rest.hidden = !opened.has(key);
        toggle.setAttribute("aria-expanded", String(opened.has(key)));
      } }, "Why");
      return h("span", { class: "sub wrap warning work-why" }, short, " ", toggle, rest);
    }
    function work(one, host, running) {
      const content = [h("i", { class: "dot " + hue(one.project), title: one.project || "No project recorded" }),
        h("span", { class: "work-label" },
        h("span", { class: "ellipsis work-title" }, one.label || "Unnamed work"),
        !running && one.reason ? waitingWhy(one) : null),
        h("span", { class: "muted" }, typeof (running ? one.heldSeconds : one.waitedSeconds) === "number"
          ? QK.span(running ? one.heldSeconds : one.waitedSeconds) : "–")];
      return h("li", null, one.id ? h("a", { class: "row", href: QK.href(context.repository, "farm", {
        host: host.role, admission: one.id }) }, ...content) : content);
    }
    // What admission judges the Mac by: its CPU's busy share as a gauge with its limit, a share at or above which
    // opens no further slot; its load over the last hour; and load, memory and screen as chips, amber when they hold
    // work back.
    function load(found, role, where) {
      if (!found) return null;
      if (found.error) return h("p", { class: "sub wrap" }, "Its load could not be read: " + found.error);
      const busy = typeof found.cpuBusy === "number", over = busy && typeof found.busyLimit === "number"
        && found.cpuBusy >= found.busyLimit;
      return [
        h("div", { class: "macgrid" },
          busy ? QK.gauge(found.cpuBusy, found.busyLimit, "CPU busy" + (typeof found.busyLimit === "number"
            ? " · limit " + Math.round(found.busyLimit) + "%" : "")) : h("p", { class: "sub" }, "CPU busy share not read"),
          h("div", { class: "macside" },
            h("div", { class: "signals" },
              over && typeof found.load === "number" ? h("span", { class: "pill flag" }, "load " + found.load.toFixed(1)) : null,
              found.memory && found.memory !== "normal" && !found.shortage ? h("span", { class: "pill flag" }, "memory " + found.memory) : null,
              found.screen !== "unlocked" ? h("span", { class: "pill flag", title: found.screen === "locked"
                ? "Lanes that need an unlocked screen wait" : null }, found.screen === "locked" ? "screen locked" : "screen not read") : null))),
        found.shortage ? shortage(found.shortage, where, found.health) : found.health ? h("p", { class: "sub wrap warning" }, found.health) : null,
      ];
    }
    // A Mac short of memory: its swap against its total with macOS's pressure, its largest processes by memory,
    // and what to free; the whole warning, as qk doctor says it, is the panel's title.
    function shortage(found, where, said) {
      const swap = found.swap, largest = found.largest || [], most = Math.max(1, ...largest.map(one => one.residentBytes));
      const free = (found.free || []).map(one => one.restarted
        ? h("span", null, "Run ", h("code", null, "sudo killall " + one.name), " on " + where + " to free " + QK.size(one.residentBytes)
          + "; launchd starts it again, so nothing is lost.")
        : h("span", null, "Quit " + one.name + " to free " + QK.size(one.residentBytes) + ", or restart " + where + "."));
      return h("div", { class: "shortage", title: said || null },
        h("p", { class: "lead" }, h("b", null, "Short of memory"), h("span", { class: "sub" }, "Runs slow, and a lane's tests may time out unreached")),
        swap ? h("div", { class: "swap" }, h("span", { class: "label" }, "Swap"),
          h("span", { class: "tnum" }, QK.size(swap.usedBytes) + " of " + QK.size(swap.totalBytes) + " · " + Math.round(100 * swap.share) + "%"),
          h("span", { class: "pill flag" }, "pressure " + swap.pressure),
          h("span", { class: "meter", role: "img", "aria-label": Math.round(100 * swap.share) + "% of swap used" },
            h("i", { class: "fill share" + Math.min(10, Math.round(10 * swap.share)) }))) : null,
        free.length ? h("p", { class: "free" }, free) : null,
        largest.length ? h("details", { class: "procs-fold" }, h("summary", null, "Largest processes"),
          h("ul", { class: "procs" }, largest.map(one => h("li", { class: one.outsized ? "outsized" : null,
            title: "PID " + one.pid + (one.outsized ? ", more than a quarter of this Mac's memory" : "") },
            h("span", { class: "ellipsis" }, one.name),
            h("span", { class: "meter" }, h("i", { class: "fill share" + Math.max(1, Math.round(10 * one.residentBytes / most)) })),
            h("span", { class: "tnum" }, QK.size(one.residentBytes)),
            h("span", { class: "sub tnum" }, typeof one.seconds === "number" ? "up " + QK.span(one.seconds) : "")))),
          h("p", { class: "sub" }, "Queuekeeper stops nothing itself, since that takes the owner's password.")) : null);
    }
    // A Mac's or device's icon, by its kind, with a badge for its state: good, bad (faded), warning or reserved.
    const BADGES = { good: "✓", bad: "✕", warning: "!", reserved: "" };
    function icon(kind, badge, label) {
      return h("span", { class: "device-icon" + (badge === "bad" ? " off" : ""), role: "img", "aria-label": label },
        h("img", { src: "/static/device-" + (["laptop", "desktop", "iphone", "ipad"].includes(kind) ? kind : "other") + ".svg", alt: "" }),
        badge ? h("span", { class: "badge " + badge, "aria-hidden": "true" }, BADGES[badge]) : null);
    }
    function macBadge(found) {
      const load = found.load || {};
      if (found.state !== "observed" || load.error) return "bad";
      const over = typeof load.cpuBusy === "number" && typeof load.busyLimit === "number" && load.cpuBusy >= load.busyLimit;
      return over || ["warning", "critical"].includes(load.memory) || load.health || load.screen === "locked" ? "warning" : "good";
    }
    // Each slot as a cell, filled in its project's hue when held and underlined when guaranteed.
    function cells(found) {
      return h("div", { class: "slots" }, (found.cells || []).map(cell => h("span", {
        class: "slot" + (cell.held ? " held " + hue(cell.project) : "") + (cell.guaranteed ? " always" : ""),
        title: (cell.held ? (cell.project || "Work with no project") + " holds this slot" : "Free")
          + (cell.guaranteed ? ", always open" : "") })));
    }
    function host(found) {
      const slots = found.slots, read = found.state === "observed";
      const hardware = (found.load || {}).hardware || {}, kinds = { laptop: "laptop", desktop: "desktop" };
      return h("div", { class: "card mac" },
        h("div", { class: "machead" }, icon(hardware.kind, macBadge(found), (kinds[hardware.kind] || "Mac") + ", " + macBadge(found)),
          h("div", { class: "macname" }, h("h2", null, found.name, read ? null : h("span", { class: "warning" }, found.state)),
            hardware.model ? h("span", { class: "sub mono" }, hardware.model) : null),
          read ? h("span", { class: "muted slotcount" }, slots.used + " of " + slots.most + " slots") : null),
        read ? [cells(found), h("div", { class: "sub" }, slots.guaranteed ? slots.guaranteed + " always open, underlined" : null)]
          : found.reasons.map(reason => h("p", { class: "sub wrap" }, reason)),
        load(found.load, found.role, found.role === "here" ? "this Mac" : found.name),
        found.holders.length ? [h("h3", { class: "label" }, "Running"), h("ul", { class: "rows pairs work" },
          found.holders.map(one => work(one, found, true)))] : null,
        found.waiters.length ? [h("h3", { class: "label" }, "Waiting"), h("ul", { class: "rows pairs work" },
          found.waiters.map(one => work(one, found, false)))] : null,
        read && !found.holders.length && !found.waiters.length ? h("p", { class: "sub" }, "Nothing is running or waiting.") : null);
    }
    const record = data.deviceRecord;
    const connectionNames = { connected: "Connected", disconnected: "Disconnected", connecting: "Connecting",
      unavailable: "Unavailable", notDetected: "Not detected", unknown: "Connection unknown" };
    const transportNames = { localNetwork: "Network", network: "Network", wired: "USB", usb: "USB" };
    const reservationNames = { released: "Unreserved", held: "Reserved", reserved: "Reserved" };
    // The Flow map heads the tab: every repository's, or this one's (queue.py's flow_map).
    const flow = data.flow ? h("div", { class: "card" }, h("h2", null, "Flow", h("span", { class: "muted" },
      context.repository ? "Who queued each entry" : "Who queued each entry, across every repository")),
      h("div", { class: "flow-map" }, flowMap(data.flow, context, context.repository ? undefined : hues))) : null;
    QK.fill(element, flow, data.hosts ? h("div", { class: "columns" }, data.hosts.map(host))
        : h("div", { class: "card" }, h("h2", null, "Macs"),
          h("p", { class: data.error ? "danger wrap" : "muted" }, data.error || "Reading the Macs…")),
      h("div", { class: "card" }, h("h2", null, "iOS devices",
        record && record.checkedAt ? h("span", { class: "muted" }, "Checked " + QK.ago(record.checkedAt)) : null),
        !record ? h("p", { class: "sub" }, "Reading device reservations…") : [
          record.error ? h("p", { class: "danger wrap" }, record.error) : null,
          record.connectionError ? h("p", { class: "warning sub wrap" }, "Connection status could not be checked: " + record.connectionError) : null,
          record.deferredTo ? h("p", { class: "warning wrap" }, "Physical-device reservations are managed on " + record.deferredTo + ". Open its dashboard to see those reservations.") : null,
          record.devices.length ? h("ul", { class: "rows pairs devices" }, record.devices.map(device => h("li", null,
            icon(device.kind, device.state === "needs recovery" || device.connection === "connecting" ? "warning"
              : ["notDetected", "disconnected", "unavailable"].includes(device.connection) ? "bad"
              : device.state !== "released" ? "reserved" : device.connection === "connected" ? "good" : null,
              (device.model || device.kind || "device") + ", " + (connectionNames[device.connection] || "connection unknown")),
            h("span", null, h("b", null, device.name),
              h("div", { class: "sub wrap" }, [device.model, device.purpose, device.owner ? "Owner: " + device.owner : null,
                device.releaseBy ? "Expected release: " + device.releaseBy : null,
                device.waiting ? QK.count(device.waiting, "recorded waiter") : null].filter(Boolean).join(" · "))),
            h("span", { class: "device-status" },
              h("span", { class: "pill " + (device.connection || "unknown"), title: "Connection status reported by Xcode" },
                (connectionNames[device.connection] || "Connection unknown")
                + (device.connection === "connected" && transportNames[device.transport] ? " · " + transportNames[device.transport] : "")),
              h("span", { class: "pill", title: "Reservation status" }, reservationNames[device.state] || device.state))))) : !record.error && !record.deferredTo
              ? h("p", { class: "sub" }, "No physical devices recorded yet. Devices appear after a reservation with qk devices take or qk devices reserve.") : null,
        ]),
      data.readAt ? h("p", { class: "sub" }, "Every project's work on each Mac. Read " + QK.ago(data.readAt) + "."
        + (data.error ? " The last reading failed: " + data.error : "")) : null);
  },
});
})();
