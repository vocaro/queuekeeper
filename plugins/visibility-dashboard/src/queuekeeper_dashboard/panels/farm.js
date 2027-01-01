(function () {
  "use strict";
  // Draws what farm.py's present says: every judgment, order and word is its; this lays them out.
  const hueOf = name => "p" + (1 + [...name].reduce((sum, letter) => (sum * 31 + letter.charCodeAt(0)) % 9973, 7) % QK.HUES);

  // The flow map (farm.py's flow_words): who has entries in the queues, then the queues, the rounds' gates, the
  // Macs they run on and main, each column in the order given. With one queue it is a column of its own; with more,
  // a node for each, in its repository's hue (hues). Dots travel the edges said to be live; the last entry to come
  // back within the hour draws a dashed arc back to whoever sent it. Its colors are app.css's, by class.
  function flowMap(model, context, hues) {
    const svg = QK.svg, W = 902, PITCH = 62, NODE = 50, TOP = 28, single = model.single;
    // Each column's left edge and width. The outer two stand a unit inside the drawing, which would clip their borders.
    const X = { agents: [1, 168], queue: [215, 136], round: [397, 176], farm: [619, 176], main: [841, 60] };
    const { queues, agents, gates, macs, back } = model;
    const CHILD = 38, macHeight = one => NODE + (one.children || []).length * CHILD;
    const farmHeight = macs.reduce((sum, one) => sum + macHeight(one) + PITCH - NODE, 0) - (PITCH - NODE);
    const rows = Math.max(2, agents.length, gates.length, macs.length, single ? 0 : queues.length);
    const body = Math.max(rows * PITCH - (PITCH - NODE), farmHeight);
    const height = TOP + body + (back ? 30 : 8), first = count => TOP + (body - (count * PITCH - (PITCH - NODE))) / 2;
    const fit = (value, most) => (value = String(value || "")).length > most ? value.slice(0, most - 1) + "…" : value;
    const text = (x, y, value, kind, anchor) => svg("text", { x, y, class: kind || null, "text-anchor": anchor || null }, value);
    const box = (x, y, width, tall, kind) => svg("rect", { x, y, width, height: tall, rx: 8, class: "node " + (kind || "") });
    const link = (to, tip, ...children) => svg("a", { href: QK.target(to, context),
      "data-vm-focus": to.to === "admission" ? "map-" + to.host + "-" + to.admission : null }, svg("title", null, tip), ...children);
    const edges = [], dots = [], nodes = [];
    function edge(x1, y1, x2, y2, kind, live) {
      const middle = (x1 + x2) / 2, name = "flow-edge-" + (edges.length + 1), seconds = 1.6 + edges.length % 3 * 0.4;
      edges.push(svg("path", { id: name, class: "edge " + kind + (live ? " live" : ""), d: `M${x1} ${y1} C ${middle} ${y1}, ${middle} ${y2}, ${x2} ${y2}` }));
      // Each draw starts its dots where the wall clock puts them, so the page's redraw every two seconds does not jolt them.
      if (live) dots.push(svg("circle", { class: "moving " + kind, r: 3.5 }, svg("animateMotion", { dur: seconds + "s",
        begin: -(Date.now() / 1000 % seconds).toFixed(2) + "s", repeatCount: "indefinite" }, svg("mpath", { href: "#" + name }))));
    }
    nodes.push(Object.keys(X).map(column => text(X[column][0] + X[column][1] / 2, 12, model.heads[column], "head", "middle")));
    const [qx, qw] = X.queue, [ax, aw] = X.agents, [rx, rw] = X.round, [fx, fw] = X.farm, [mx, mw] = X.main;
    // The queues: one as a column, or a node for each repository
    const queueY = {};
    if (single) {
      const one = queues[0], y = TOP + body / 2;
      queueY[one.name] = y;
      nodes.push(box(qx, TOP, qw, body, one.held ? "held" : ""),
        text(qx + qw / 2, y - 4, one.waiting, "big", "middle"), text(qx + qw / 2, y + 14, "waiting", "sub", "middle"),
        one.held ? text(qx + qw / 2, y + 32, "held", "sub danger", "middle")
          : one.inRound ? text(qx + qw / 2, y + 32, one.inRound, "sub", "middle") : null);
    } else queues.forEach((one, index) => {
      const y = first(queues.length) + index * PITCH;
      queueY[one.name] = y + NODE / 2;
      if (one.quiet) return nodes.push(svg("g", null, svg("title", null, one.quiet.join(", ")), box(qx, y, qw, NODE, one.kind),
        text(qx + 12, y + 22, one.name, "name"), text(qx + 12, y + 40, one.said, "sub")));
      nodes.push(link(one.link, one.tip, box(qx, y, qw, NODE, one.kind),
        svg("circle", { cx: qx + 14, cy: y + 18, r: 4.5, class: "agent " + (hues[one.name] || "") }),
        text(qx + 24, y + 22, fit(one.name, 14), "name"),
        text(qx + 12, y + 40, fit(one.said, 20), "sub" + (one.alarm ? " danger" : ""))));
    });
    // Agents, each with an edge to every queue it has entries in
    if (!agents.length) nodes.push(box(ax, first(1), aw, NODE, "idle"), text(ax + 12, first(1) + 30, model.noAgents, "sub"));
    agents.forEach((one, index) => {
      const y = first(agents.length) + index * PITCH, kind = { back: "danger", plain: "", agent: hueOf(one.name) }[one.color];
      const drawn = [box(ax, y, aw, NODE, one.back ? "back" : ""), svg("circle", { cx: ax + 16, cy: y + 18, r: 5, class: "agent " + kind }),
        text(ax + 28, y + 22, fit(one.name, 19), "name"), text(ax + 12, y + 40, QK.said(one.said), "sub" + (one.back ? " danger" : ""))];
      nodes.push(one.link ? link(one.link, one.tip, drawn) : drawn);
      one.edges.forEach(found => edge(ax + aw, y + NODE / 2, qx, queueY[found.queue], "submit " + kind, found.live));
    });
    // The rounds' gates
    const gateY = {};
    if (!gates.length) nodes.push(box(rx, first(1), rw, NODE, "idle"), text(rx + 12, first(1) + 22, model.noRound, "name"),
      text(rx + 12, first(1) + 40, model.noRoundSub, "sub"));
    gates.forEach((one, index) => {
      const y = gateY[one.key] = first(gates.length) + index * PITCH;
      nodes.push(link(one.link, one.tip, box(rx, y, rw, NODE, one.waiting ? "waiting" : "running"),
        single ? null : svg("circle", { cx: rx + 14, cy: y + 18, r: 4.5, class: "agent " + (hues[one.repository] || "") }),
        text(rx + (single ? 12 : 24), y + 22, fit(one.title, single ? 15 : 14), "name"),
        text(rx + rw - 10, y + 22, QK.since(one.began), "sub", "end"),
        text(rx + 12, y + 40, fit(one.sub, 26), "sub" + (one.waiting ? " warning" : ""))));
      if (one.onQueue) edge(qx + qw, queueY[one.repository], rx, y + NODE / 2, "test", one.live);
    });
    // The Macs, each with a cell for every slot it can open
    if (!macs.length) nodes.push(box(fx, first(1), fw, NODE, "idle"), text(fx + 12, first(1) + 30, model.noMacs, "sub"));
    let farmY = TOP + (body - farmHeight) / 2;
    const hostAnchors = [];
    macs.forEach(one => {
      const y = farmY;
      hostAnchors.push(y + NODE / 2);
      farmY += macHeight(one) + PITCH - NODE;
      const cells = one.read ? Array.from({ length: one.cells }, (_, cell) => svg("rect", { x: fx + 12 + cell * 13, y: y + 30, width: 10, height: 10,
        rx: 2.5, class: "cell" + (cell < one.used ? " held" : "") })) : [text(fx + 12, y + 40, one.stateSaid, "sub warning")];
      nodes.push(link(model.farm, one.name, box(fx, y, fw, NODE, one.running ? "running" : ""),
        text(fx + 12, y + 20, fit(one.short, 16), "name"),
        one.read ? text(fx + fw - 10, y + 20, one.usedSaid, "sub", "end") : null, cells));
      one.edges.forEach(found => edge(rx + rw, gateY[found.gate] + NODE / 2, fx, y + NODE / 2, "test", found.live));
      (one.children || []).forEach((child, index) => {
        const cy = y + NODE + index * CHILD, cx = fx + (child.kind === "guest" ? 20 : 10), cw = fx + fw - cx;
        const drawn = [box(cx, cy + 3, cw, CHILD - 5, child.kind === "guest" ? "guest" : "profile"),
          text(cx + 9, cy + 16, fit(child.title, 21), "name"), text(cx + 9, cy + 30, fit(child.sub, 25), "sub")];
        nodes.push(child.link ? link(child.link, child.tip, drawn) : svg("g", null, svg("title", null, child.tip), drawn));
        child.edges.forEach(found => edge(rx + rw, gateY[found.gate] + NODE / 2, cx, cy + CHILD / 2, "test", found.live));
      });
    });
    // Main, where what passes lands
    const mainY = TOP + body / 2 - 35;
    nodes.push(link(model.main, "Landed today", box(mx, mainY, mw, 70, "main"),
      text(mx + mw / 2, mainY + 18, "main", "name good", "middle"), text(mx + mw / 2, mainY + 46, model.landed, "big small", "middle"),
      text(mx + mw / 2, mainY + 62, "landed", "sub", "middle")));
    const mid = TOP + body / 2;
    const from = macs.some(one => (one.children || []).length) ? hostAnchors.reduce((nearest, y) =>
      Math.abs(y - mid) < Math.abs(nearest - mid) ? y : nearest, hostAnchors[0]) : mid;
    edge(macs.length ? fx + fw : rx + rw, from, mx, mid, "land", false);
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
    return svg("svg", { viewBox: `0 0 ${W} ${height}`, role: "group", "aria-label": model.label }, edges, dots, nodes);
  }

QK.panel("farm", {
  render(element, data, context) {
    const h = QK.h;
    const focused = element.contains(document.activeElement) ? document.activeElement.getAttribute("data-vm-focus") : null;
    if (data.admission) {
      const one = data.admission;
      return QK.fill(element,
        h("p", null, h("a", { href: QK.href(context.repository, "farm") }, "‹ Back to Farm")),
        h("div", { class: "card hero" }, h("h1", null, one.heading), h("p", { class: "mono wrap" }, one.id)),
        one.missing ? h("div", { class: "card" }, h("p", null, one.missing)) : [
          h("div", { class: "card" }, h("h2", null, "Recorded label"), h("pre", { class: "log" }, one.title)),
          one.waitingWhy ? h("div", { class: "card" }, h("h2", null, one.waitingWhy.heading),
            h("p", { class: "wrap" }, one.waitingWhy.text),
            one.waitingWhy.stale ? h("p", { class: "sub warning" }, one.waitingWhy.stale) : null,
            one.waitingWhy.away ? h("p", { class: "sub" }, one.waitingWhy.away) : null) : null,
          one.stranded ? h("div", { class: "banner warning" }, one.stranded) : null,
          h("div", { class: "card" }, h("h2", null, "Details"), QK.facts(one.facts, context)),
        ]);
    }
    // One hue per project across the page, from the slots held now and the queues in the flow map.
    const hues = QK.repositoryHues([...(data.macs || []).flatMap(found => [...found.cells.map(cell => cell.project),
      ...found.holders.map(one => one.project), ...found.waiters.map(one => one.project)]),
      ...(data.flow ? data.flow.queues.flatMap(one => one.quiet || [one.name]) : [])]);
    const hue = project => project ? hues[project] || "other" : "other";
    // Why a request waits: in brief, then the whole behind a Why toggle that stays open across the page's redraw.
    // The row is a link, so the toggle does not follow it.
    const opened = context.state.why || (context.state.why = new Set());
    function waitingWhy(one) {
      if (!one.why) return h("span", { class: "sub wrap warning work-why" }, one.brief);
      const key = one.id || one.label, rest = h("span", { class: "work-why-rest wrap", hidden: !opened.has(key) }, one.why);
      const toggle = h("button", { type: "button", class: "why-toggle", "aria-expanded": String(opened.has(key)), onclick: event => {
        event.preventDefault();
        event.stopPropagation();
        if (opened.has(key)) opened.delete(key); else opened.add(key);
        rest.hidden = !opened.has(key);
        toggle.setAttribute("aria-expanded", String(opened.has(key)));
      } }, "Why");
      return h("span", { class: "sub wrap warning work-why" }, one.brief, " ", toggle, rest);
    }
    function work(one) {
      const content = [h("i", { class: "dot " + hue(one.project), title: one.projectTitle }),
        h("span", { class: "work-label" }, h("span", { class: "ellipsis work-title" }, one.title), one.brief ? waitingWhy(one) : null),
        h("span", { class: "muted" }, one.elapsed)];
      return h("li", null, one.link ? h("a", { class: "row", href: QK.target(one.link, context) }, ...content) : content);
    }
    // What admission judges the Mac by: its CPU's busy share as a gauge with its limit, and the flags that hold work back.
    function condition(found) {
      if (!found) return null;
      if (found.error) return h("p", { class: "sub wrap" }, found.error);
      return [
        h("div", { class: "macgrid" },
          found.gauge ? QK.gauge(found.gauge.share, found.gauge.limit, found.gauge.caption, found.gauge.over) : h("p", { class: "sub" }, found.unread),
          h("div", { class: "macside" }, h("div", { class: "signals" },
            found.flags.map(flag => h("span", { class: "pill flag", title: flag.title || null }, flag.text))))),
        found.shortage ? shortage(found.shortage) : found.health ? h("p", { class: "sub wrap warning" }, found.health) : null,
      ];
    }
    // A Mac short of memory: its swap with macOS's pressure, its largest processes by memory, and what to free.
    function shortage(found) {
      const swap = found.swap;
      return h("div", { class: "shortage", title: found.title || null },
        h("p", { class: "lead" }, h("b", null, found.heading), h("span", { class: "sub" }, found.note)),
        swap ? h("div", { class: "swap" }, h("span", { class: "label" }, "Swap"), h("span", { class: "tnum" }, swap.text),
          h("span", { class: "pill flag" }, swap.pressure),
          h("span", { class: "meter", role: "img", "aria-label": swap.label }, h("i", { class: "fill share" + swap.tenths }))) : null,
        found.free.length ? h("p", { class: "free" }, found.free.map(one => one.command
          ? h("span", null, one.before, h("code", null, one.command), one.after) : h("span", null, one.text))) : null,
        found.largest.length ? h("details", { class: "procs-fold" }, h("summary", null, "Largest processes"),
          h("ul", { class: "procs" }, found.largest.map(one => h("li", { class: one.outsized ? "outsized" : null, title: one.title },
            h("span", { class: "ellipsis" }, one.name),
            h("span", { class: "meter" }, h("i", { class: "fill share" + one.tenths })),
            h("span", { class: "tnum" }, one.size), h("span", { class: "sub tnum" }, one.uptime)))),
          h("p", { class: "sub" }, found.footnote)) : null);
    }
    // A Mac's or device's icon, by its kind, with the badge, glyph and fading farm.py's icon gives it.
    function icon(found) {
      return h("span", { class: "device-icon" + (found.faded ? " off" : ""), role: "img", "aria-label": found.label },
        h("img", { src: "/static/device-" + found.kind + ".svg", alt: "" }),
        found.badge ? h("span", { class: "badge " + found.badge, "aria-hidden": "true" }, found.glyph) : null);
    }
    // Each slot as a cell, filled in its project's hue when held and underlined when guaranteed.
    function cells(found) {
      return h("div", { class: "slots" }, found.cells.map(cell => h("span", {
        class: "slot" + (cell.held ? " held " + hue(cell.project) : "") + (cell.guaranteed ? " always" : ""), title: cell.title })));
    }
    function environments(found) {
      const inventory = found.environments;
      if (!inventory) return null;
      const profiles = inventory.profiles.map(profile => h("li", { class: "vm-profile" },
        h("div", { class: "vm-heading" }, h("span", { class: "vm-glyph", "aria-hidden": "true" }, "▣"),
          h("b", { class: "wrap" }, "VM ", profile.name), h("span", { class: "pill" + (profile.warning ? " warning" : "") }, profile.status)),
        h("p", { class: "sub wrap" }, profile.sub, " · ", profile.capacity),
        profile.verified ? h("p", { class: "sub wrap" }, profile.verified) : null,
        profile.reason ? h("p", { class: "sub wrap warning" }, profile.reason) : null,
        profile.next ? h("p", { class: "sub wrap" }, h("code", null, profile.next)) : null,
        profile.guests.length ? h("ul", { class: "vm-guests" }, profile.guests.map(guest => h("li", null,
          h("a", { href: QK.target(guest.link, context), class: "vm-guest", "data-vm-focus": "card-" + found.role + "-" + guest.id }, h("b", null, guest.title),
            h("span", { class: "sub wrap" }, guest.jobSaid), h("span", { class: guest.warning ? "warning" : "sub" }, guest.status),
            h("span", { class: "sub" }, guest.elapsed))))) : h("p", { class: "sub" }, profile.empty)));
      const list = h("ul", { class: "vm-profiles" }, profiles);
      const folds = context.state.vmProfiles || (context.state.vmProfiles = new Set());
      const fold = h("details", { open: folds.has(found.role) }, h("summary", { "data-vm-focus": "fold-" + found.role }, inventory.foldTitle), list);
      fold.addEventListener("toggle", () => { if (fold.open) folds.add(found.role); else folds.delete(found.role); });
      return h("section", { class: "vm-inventory" }, h("h3", { class: "label" }, inventory.slots),
        inventory.reason ? h("p", { class: "sub wrap warning" }, inventory.reason) : null,
        inventory.next ? h("p", { class: "sub wrap" }, h("code", null, inventory.next)) : null, inventory.fold ? fold : list);
    }
    function mac(found) {
      return h("div", { class: "card mac" },
        h("div", { class: "machead" }, icon(found.icon),
          h("div", { class: "macname" }, h("h2", null, found.name, found.stateSaid ? h("span", { class: "warning" }, found.stateSaid) : null),
            found.model ? h("span", { class: "sub mono" }, found.model) : null),
          found.slotsSaid ? h("span", { class: "muted slotcount" }, found.slotsSaid) : null),
        found.read ? [cells(found), h("div", { class: "sub" }, found.guaranteedSaid)]
          : found.reasons.map(reason => h("p", { class: "sub wrap" }, reason)),
        condition(found.condition),
        environments(found),
        found.holders.length ? [h("h3", { class: "label" }, "Running"), h("ul", { class: "rows pairs work" }, found.holders.map(work))] : null,
        found.waiters.length ? [h("h3", { class: "label" }, "Waiting"), h("ul", { class: "rows pairs work" }, found.waiters.map(work))] : null,
        found.empty && !found.holders.length && !found.waiters.length ? h("p", { class: "sub" }, found.empty) : null);
    }
    const record = data.devices;
    // The Flow map heads the tab: every repository's, or this one's.
    const flow = data.flow ? h("div", { class: "card" }, h("h2", null, "Flow", h("span", { class: "muted" }, data.flow.heading)),
      h("div", { class: "flow-map" }, flowMap(data.flow, context, context.repository ? {} : hues))) : null;
    QK.fill(element, flow, data.macs ? h("div", { class: "columns farm-macs" }, data.macs.map(mac))
        : h("div", { class: "card" }, h("h2", null, "Macs"), h("p", { class: data.error ? "danger wrap" : "muted" }, data.macsMissing)),
      h("div", { class: "card" }, h("h2", null, "Devices", record.checked ? h("span", { class: "muted" }, QK.said(record.checked)) : null),
        record.reading ? h("p", { class: "sub" }, record.reading) : [
          record.error ? h("p", { class: "danger wrap" }, record.error) : null,
          record.connectionError ? h("p", { class: "warning sub wrap" }, record.connectionError) : null,
          record.deferred ? h("p", { class: "warning wrap" }, record.deferred) : null,
          record.devices.length ? h("ul", { class: "rows pairs devices" }, record.devices.map(device => h("li", null,
            icon(device.icon),
            h("span", null, h("b", null, device.name), h("div", { class: "sub wrap" }, device.sub)),
            h("span", { class: "device-status" },
              h("span", { class: "pill " + device.connectionTone, title: device.connectionTitle }, device.connectionSaid),
              h("span", { class: "pill", title: device.reservationTitle }, device.reservationSaid))))) : record.empty ? h("p", { class: "sub" }, record.empty) : null,
        ]),
      data.read ? h("p", { class: "sub" }, QK.said(data.read)) : null);
    if (focused) {
      const replacement = [...element.querySelectorAll("[data-vm-focus]")].find(one => one.getAttribute("data-vm-focus") === focused);
      if (replacement) replacement.focus({ preventScroll: true });
    }
  },
});
})();
