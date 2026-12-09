(function () {
  "use strict";

  // The queues as things: a column for each repository over a main line. Above it, what is being tested sits at the
  // bottom, filling as its run goes, and what waits is stacked on top in the order it is taken, each block as tall as
  // a floor plus the time it is expected to take, marked with when it may land. Below it, what landed or came back
  // most recently, newest nearest the line. Rules for the edges: no repository says so; a queue with nothing testing
  // or waiting and no hold has no column, and a line names those idle queues; when every queue is idle, it says so
  // and lists the last LANDED that landed or came back anywhere, each with its repository; a column shows its first
  // SHOWN blocks and folds the rest into one; the columns wrap into rows of PER_ROW, each over its own main line; a
  // column is never wider than WIDEST, so one queue stays a column.
  function tower(data, context, hues) {
    const h = QK.h, svg = QK.svg, now = Date.now() / 1000;
    const MIN = 44, PX = 11, GAP = 14, W = 900, PER_ROW = 5, WIDEST = 420, SHOWN = 6, TALLEST = 420, STEP = 3, LANDED = 5;
    const repos = (data.repositories || []).filter(one => !one.error);
    if (!repos.length) return h("p", { class: "sub" }, "No repository has a queue yet. One appears here once qk land or qk queue add is run in it.");
    const fit = (value, most) => (value = String(value || "")).length > most ? value.slice(0, Math.max(1, most - 1)) + "…" : value;
    const clock = at => QK.clock(at).replace(/:\d\d$/, "");  // as the lists say a landing, to the minute
    const ago = at => { const minutes = Math.max(1, Math.round((now - at) / 60)); return minutes < 60 ? minutes + "m ago" : minutes < 1440 ? Math.round(minutes / 60) + "h ago" : Math.round(minutes / 1440) + "d ago"; };
    // A subject in as many lines of chars as fit, broken between words, the last cut with an ellipsis.
    const wrap = (value, chars, most) => {
      const words = String(value || "").split(/\s+/).filter(Boolean), lines = [];
      while (words.length && lines.length < most) {
        let line = words.shift();
        while (words.length && (line + " " + words[0]).length <= chars) line += " " + words.shift();
        lines.push(line);
      }
      if (words.length) lines[lines.length - 1] = fit(lines[lines.length - 1] + " " + words.join(" "), chars);
      return lines.map(line => fit(line, chars));
    };
    const lands = one => one.landing && typeof one.landing.to === "number" ? one.landing.to : null;
    let columns = repos.map(repo => {
      const round = (data.rounds || []).find(one => one.repository === repo.name);
      const active = (data.active || []).filter(one => one.repository === repo.name);
      const pending = (data.pending || []).filter(one => one.repository === repo.name);
      const blocks = [], seen = new Set(), usual = repo.medianGateSeconds || 300;
      let floor = now;
      for (const gate of (round ? round.gates : [])) {
        const mine = active.filter(one => (gate.entries || []).includes(one.id) && !seen.has(one.id));
        mine.forEach(one => seen.add(one.id));
        if (!mine.length) continue;
        const known = mine.map(lands).filter(Boolean), late = known.length && Math.max(...known) < now;
        const top = known.length && !late ? Math.max(floor + 60, ...known) : floor + usual / 2;
        blocks.push({ kind: gate.waiting ? "testing waiting" : late ? "testing late" : "testing", entries: mine, from: floor, top, began: gate.began,
          when: gate.waiting ? "waiting for a Mac" : late ? "past its usual time" : known.length ? "lands " + clock(top) : "time unknown" });
        floor = top;
      }
      for (const one of pending) {
        const known = lands(one), top = Math.max(floor + 60, known || floor + usual);
        blocks.push({ kind: "queued", entries: [one], from: floor, top, when: known ? "lands " + clock(known) : "time unknown" });
        floor = top;
      }
      if (blocks.length > SHOWN) {
        const rest = blocks.splice(SHOWN - 1), known = rest.every(block => block.when.startsWith("lands"));
        blocks.push({ kind: "queued more", entries: rest.flatMap(block => block.entries), from: rest[0].from, top: rest[rest.length - 1].top,
          when: known ? "last lands " + clock(rest[rest.length - 1].top) : "times unknown", more: rest.reduce((n, block) => n + block.entries.length, 0) });
      }
      const jobs = blocks.reduce((n, block) => n + block.entries.length, 0);
      return { name: repo.name, repo, blocks, jobs, held: repo.held, stopped: !repo.worker && jobs > 0,
        recent: repo.recent || [], today: repo.settledToday || 0 };
    });
    const idle = columns.filter(one => !one.jobs && !one.held);
    columns = columns.filter(one => one.jobs || one.held);
    const named = idle.slice(0, 8).flatMap((one, at) => [at ? ", " : "", h("a", { href: QK.href(one.name, "queue") }, one.name)]);
    const idleLine = idle.length ? h("p", { class: "sub tower-idle" }, columns.length ? "Idle: " : "", named,
      idle.length > 8 ? " and " + (idle.length - 8) + " more" : "") : null;
    if (!columns.length) {
      const last = idle.flatMap(one => one.recent.map(found => ({ ...found, repository: found.repository || one.name })))
        .sort((a, b) => b.settled - a.settled).slice(0, LANDED);
      return [h("p", null, idle.length === 1 ? "The queue is idle: nothing is testing or waiting." : "Every queue is idle: nothing is testing or waiting in any of the " + idle.length + "."),
        last.length ? h("ul", { class: "rows tower-landed" }, last.map(one => h("li", { class: one.state === "landed" ? null : "back" },
          QK.tag(one.repository, hues[one.repository]),
          h("a", { class: "ellipsis", href: QK.href(one.repository, "queue", { entry: one.id }) }, one.subject || one.id),
          h("span", { class: "sub nowrap" }, (one.state === "landed" ? "landed " : "came back ") + ago(one.settled))))) : null,
        idle.length > 1 ? h("p", { class: "sub" }, "Queues: ", named, idle.length > 8 ? " and " + (idle.length - 8) + " more" : "") : null];
    }
    // Below main, a column's last LANDED, then how many more settled today, which the day's count (settledToday) says.
    const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
    for (const column of columns) {
      column.landed = column.recent.slice(0, LANDED);
      column.more = Math.max(0, column.today - column.landed.filter(one => one.settled >= midnight).length);
    }
    const rows = [];
    for (let at = 0; at < columns.length; at += PER_ROW) rows.push(columns.slice(at, at + PER_ROW));
    const width = Math.min(WIDEST, (W - GAP * (Math.min(PER_ROW, columns.length) - 1)) / Math.min(PER_ROW, columns.length));
    // One scale for every row: a block is MIN tall, and PX a minute more, less where the tallest column would pass TALLEST.
    const minutes = column => column.blocks.reduce((sum, block) => sum + (block.top - block.from) / 60, 0);
    const px = Math.max(0, Math.min(PX, ...columns.map(column => (TALLEST - column.blocks.length * (MIN + STEP)) / Math.max(1, minutes(column)))));
    const tall = block => MIN + (block.top - block.from) / 60 * px;
    return rows.map((row, rowAt) => {
      const wide = row.length * width + (row.length - 1) * GAP, HEAD = 26;
      const stack = Math.max(MIN * 2, ...row.map(column => column.blocks.reduce((sum, block) => sum + tall(block) + STEP, 0)));
      const mainY = HEAD + stack + 8, landed = Math.max(1, ...row.map(column => column.landed.length));
      const extra = row.some(column => column.more);
      const H = mainY + 24 + landed * 33 + (extra ? 22 : 6), parts = [];
      row.forEach((column, index) => {
        const x = index * (width + GAP), hue = hues[column.name] || "other", chars = Math.floor(width / 7.6);
        const state = column.held ? "held" : column.stopped ? "no worker" : QK.count(column.jobs, "job");
        const head = [svg("circle", { class: "agent " + hue, cx: x + 7, cy: 12, r: 4.5 }),
          svg("text", { class: "name", x: x + 17, y: 16 }, fit(column.name, chars - (state.length > 6 ? 9 : 5))),
          svg("text", { class: "sub" + (column.held ? " danger" : column.stopped ? " warning" : ""), x: x + width, y: 16, "text-anchor": "end" }, state)];
        parts.push(svg("a", { href: QK.href(column.name, "queue") }, head));
        parts.push(svg("rect", { class: "tube" + (column.held ? " held" : ""), x, y: HEAD, width, height: stack + 6, rx: 8 }));
        let y = mainY - 4;
        if (!column.blocks.length) parts.push(svg("text", { class: "sub", x: x + width / 2, y: mainY - 16, "text-anchor": "middle" },
          column.held ? "held, nothing waiting" : "nothing waiting"));
        for (const block of column.blocks) {
          const height = tall(block), top = y - height, first = block.entries[0];
          const label = block.more ? ["+" + block.more + " more"] : wrap(first.subject || first.id, chars, Math.max(1, Math.floor((height - 26) / 17)));
          const item = [svg("title", null, block.entries.map(one => one.subject).join("\n")),
            svg("rect", { class: "block " + block.kind, x: x + 4, y: top, width: width - 8, height, rx: 6 })];
          if (block.kind.startsWith("testing") && !block.kind.includes("waiting") && block.began) {
            const share = block.kind.includes("late") ? 1 : Math.max(0, Math.min(1, (now - block.began) / Math.max(60, block.top - block.began)));
            item.push(svg("rect", { class: "progress" + (block.kind.includes("late") ? " late" : ""), x: x + 4, y: top + height * (1 - share), width: width - 8, height: height * share, rx: 6 }));
          }
          item.push(...label.map((line, at) => svg("text", { class: "jobname", x: x + 12, y: top + 18 + at * 17 }, line)),
            svg("text", { class: "when" + (block.kind.includes("late") ? " warning" : ""), x: x + width - 12, y: top + height - 8, "text-anchor": "end" }, block.when));
          if (block.entries.length > 1 && !block.more) item.push(svg("text", { class: "when", x: x + 12, y: top + height - 8 }, "+" + (block.entries.length - 1)));
          parts.push(svg("a", { href: block.more ? QK.href(column.name, "queue") : QK.href(column.name, "queue", { entry: first.id }) }, item));
          y = top - STEP;
        }
        column.landed.forEach((one, at) => {
          const ry = mainY + 24 + at * 33, back = one.state !== "landed";
          const said = (back ? "came back " : "") + ago(one.settled);
          parts.push(svg("a", { href: QK.href(one.repository || column.name, "queue", { entry: one.id }) }, svg("title", null, one.subject),
            svg("rect", { class: "block " + (back ? "back" : "landed"), x: x + 4, y: ry, width: width - 8, height: 28, rx: 6 }),
            svg("text", { class: "jobname", x: x + 12, y: ry + 18 }, fit(one.subject, Math.max(3, chars - Math.ceil(said.length * 0.85) - 2))),
            svg("text", { class: "when", x: x + width - 12, y: ry + 18, "text-anchor": "end" }, said)));
        });
      });
      row.forEach((column, index) => {
        const x = index * (width + GAP);
        if (column.more) parts.push(svg("a", { href: QK.href(column.name, "history") },
          svg("text", { class: "when", x: x + width / 2, y: mainY + 24 + landed * 33 + 12, "text-anchor": "middle" }, "+" + column.more + " more today")));
      });
      parts.push(svg("line", { class: "main", x1: 0, x2: wide, y1: mainY + 6, y2: mainY + 6 }),
        svg("text", { class: "mainlabel", x: wide / 2, y: mainY + 19, "text-anchor": "middle" }, "main" + (!rowAt && data.counts && typeof data.counts.landed === "number" ? " · " + data.counts.landed + " landed today" : "")));
      return svg("svg", { class: "tower", viewBox: `0 0 ${wide} ${H}`, width: wide, role: "img",
        "aria-label": "Each repository's queue: what is tested at the bottom, what waits stacked on top, and what landed below main" }, parts);
    }).concat(idleLine ? [idleLine] : []);
  }

  // Every repository's queue at once: their health, what needs someone, the Queues picture, and the lists of every
  // round being tested and every entry waiting, oldest first.
  function everywhere(element, data, context) {
    const h = QK.h, hues = QK.repositoryHues(data.repositories.map(one => one.name));
    QK.fill(element,
      h("div", { class: "card hero" }, QK.section(data.sections, "verdict", context)),
      QK.section(data.sections, "attention", context, hues),
      h("div", { class: "card" }, h("h2", null, "Queues", h("span", { class: "muted" }, "Tested at the bottom, waiting stacked on top, landed below main")),
        h("div", { class: "tower-wrap" }, tower(data, context, hues))),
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
    QK.fill(element,
      h("div", { class: "card hero" }, QK.section(data.sections, "verdict", context)),
      QK.section(data.sections, "attention", context),
      QK.section(data.sections, "queue", context));
  },
});
})();
