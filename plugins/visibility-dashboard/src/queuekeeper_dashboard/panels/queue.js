(function () {
  "use strict";

  // The queues as things, as the server says them (queue.tower): a column for each repository over a main line. Above
  // it, what is being tested sits at the bottom, filling as its run goes, and what waits is stacked on top in the order
  // it is taken, each block as tall as a floor plus the minutes it is expected to take, marked with when it may land.
  // Below it, what landed or came back most recently, newest nearest the line. The script lays them out: the columns
  // wrap into rows of PER_ROW, each over its own main line; a column is never wider than WIDEST, so one queue stays a
  // column; and every row takes one scale, a block MIN tall and PX a minute more, less where the tallest column would
  // pass TALLEST.
  function tower(data, context, hues) {
    const h = QK.h, svg = QK.svg, picture = data.tower;
    const MIN = 44, PX = 11, GAP = 14, W = 900, PER_ROW = 5, WIDEST = 420, TALLEST = 420, STEP = 3;
    if (picture.empty) return h("p", { class: "sub" }, picture.empty);
    const fit = (value, most) => (value = String(value || "")).length > most ? value.slice(0, Math.max(1, most - 1)) + "…" : value;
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
    const named = picture.idle ? [picture.idle.queues.flatMap((one, at) => [at ? ", " : "", h("a", { href: QK.target(one.link, context) }, one.name)]), picture.idle.rest] : null;
    const idleLine = named ? h("p", { class: "sub tower-idle" }, picture.lead, named) : null;
    const columns = picture.columns;
    if (!columns.length) return [h("p", null, picture.quiet),
      picture.last.length ? h("ul", { class: "rows tower-landed" }, picture.last.map(one => h("li", { class: one.back ? "back" : null },
        QK.tag(one.repository, hues[one.repository]),
        h("a", { class: "ellipsis", href: QK.target(one.link, context) }, one.subject || one.id),
        h("span", { class: "sub nowrap" }, QK.said(one.said))))) : null,
      picture.queues ? h("p", { class: "sub" }, picture.queues, named) : null];
    const rows = [];
    for (let at = 0; at < columns.length; at += PER_ROW) rows.push(columns.slice(at, at + PER_ROW));
    const width = Math.min(WIDEST, (W - GAP * (Math.min(PER_ROW, columns.length) - 1)) / Math.min(PER_ROW, columns.length));
    const minutes = column => column.blocks.reduce((sum, block) => sum + block.minutes, 0);
    const px = Math.max(0, Math.min(PX, ...columns.map(column => (TALLEST - column.blocks.length * (MIN + STEP)) / Math.max(1, minutes(column)))));
    const tall = block => MIN + block.minutes * px;
    return rows.map((row, rowAt) => {
      const wide = row.length * width + (row.length - 1) * GAP, HEAD = 26;
      const stack = Math.max(MIN * 2, ...row.map(column => column.blocks.reduce((sum, block) => sum + tall(block) + STEP, 0)));
      const mainY = HEAD + stack + 8, landed = Math.max(1, ...row.map(column => column.landed.length));
      const extra = row.some(column => column.more);
      const H = mainY + 24 + landed * 33 + (extra ? 22 : 6), parts = [];
      row.forEach((column, index) => {
        const x = index * (width + GAP), hue = hues[column.name] || "other", chars = Math.floor(width / 7.6);
        const head = [svg("circle", { class: "agent " + hue, cx: x + 7, cy: 12, r: 4.5 }),
          svg("text", { class: "name", x: x + 17, y: 16 }, fit(column.name, chars - (column.state.length > 6 ? 9 : 5))),
          svg("text", { class: "sub" + (column.tone ? " " + column.tone : ""), x: x + width, y: 16, "text-anchor": "end" }, column.state)];
        parts.push(svg("a", { href: QK.target(column.link, context) }, head));
        parts.push(svg("rect", { class: "tube" + (column.held ? " held" : ""), x, y: HEAD, width, height: stack + 6, rx: 8 }));
        let y = mainY - 4;
        if (!column.blocks.length) parts.push(svg("text", { class: "sub", x: x + width / 2, y: mainY - 16, "text-anchor": "middle" }, column.nothing));
        for (const block of column.blocks) {
          const height = tall(block), top = y - height;
          const label = block.more ? [block.subject] : wrap(block.subject, chars, Math.max(1, Math.floor((height - 26) / 17)));
          const item = [svg("title", null, block.title),
            svg("rect", { class: "block " + block.kind, x: x + 4, y: top, width: width - 8, height, rx: 6 })];
          if (block.share !== null) item.push(svg("rect", { class: "progress" + (block.late ? " late" : ""), x: x + 4, y: top + height * (1 - block.share),
            width: width - 8, height: height * block.share, rx: 6 }));
          item.push(...label.map((line, at) => svg("text", { class: "jobname", x: x + 12, y: top + 18 + at * 17 }, line)),
            svg("text", { class: "when" + (block.late ? " warning" : ""), x: x + width - 12, y: top + height - 8, "text-anchor": "end" }, QK.said(block.when)));
          if (block.plus) item.push(svg("text", { class: "when", x: x + 12, y: top + height - 8 }, block.plus));
          parts.push(svg("a", { href: QK.target(block.link, context) }, item));
          y = top - STEP;
        }
        column.landed.forEach((one, at) => {
          const ry = mainY + 24 + at * 33, said = QK.said(one.said);
          parts.push(svg("a", { href: QK.target(one.link, context) }, svg("title", null, one.subject),
            svg("rect", { class: "block " + (one.back ? "back" : "landed"), x: x + 4, y: ry, width: width - 8, height: 28, rx: 6 }),
            svg("text", { class: "jobname", x: x + 12, y: ry + 18 }, fit(one.subject, Math.max(3, chars - Math.ceil(said.length * 0.85) - 2))),
            svg("text", { class: "when", x: x + width - 12, y: ry + 18, "text-anchor": "end" }, said)));
        });
      });
      row.forEach((column, index) => {
        const x = index * (width + GAP);
        if (column.more) parts.push(svg("a", { href: QK.target(column.more.link, context) },
          svg("text", { class: "when", x: x + width / 2, y: mainY + 24 + landed * 33 + 12, "text-anchor": "middle" }, column.more.text)));
      });
      parts.push(svg("line", { class: "main", x1: 0, x2: wide, y1: mainY + 6, y2: mainY + 6 }),
        svg("text", { class: "mainlabel", x: wide / 2, y: mainY + 19, "text-anchor": "middle" }, rowAt ? picture.main : picture.mainToday));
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
      QK.section([data.ownerInbox].filter(Boolean), "owner-inbox", context, hues),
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
