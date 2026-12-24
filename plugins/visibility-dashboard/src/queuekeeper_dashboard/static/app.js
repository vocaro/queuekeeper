// The dashboard's page: the header, the routes, and the loop that asks a panel's data and has the panel draw it.
// A panel's script calls QK.panel(NAME, {render(element, data, context), query(context)}) and draws with QK.h, which
// only ever sets text, so nothing the queue or a log says is read as markup. The page opens on every repository at
// once, at / and /all/TAB, where context.repository is null; the header's picker narrows it to one, at /r/NAME/TAB.
(function () {
  "use strict";
  const QK = window.QK = { panels: {}, POLL: 2000 };
  const main = document.getElementById("main");
  const state = { panels: [], repositories: [], route: null, generation: 0, timer: null, context: null, scripts: {} };

  QK.h = function (tag, attributes, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attributes || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (name === "class") element.className = value;
      else if (name === "width") element.style.width = value;
      else if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
      else element.setAttribute(name, value === true ? "" : value);
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      element.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return element;
  };
  // The sections a panel's Python describes as data (now.py), drawn. They say what is shown, in which words and how
  // pressing it is; these only draw it. The developer guide documents their vocabulary.
  // A text is a string, or a list of strings and times, {at, as}, each said as the page's clock has it.
  QK.said = function (text) {
    const how = { since: QK.since, ago: QK.ago, clock: QK.clock, minute: at => QK.clock(at).replace(/:\d\d$/, ""), roughly: QK.roughly,
      time: at => new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) };
    if (Array.isArray(text)) return text.map(QK.said).join("");
    return text && typeof text === "object" ? how[text.as](text.at) : text === null || text === undefined ? "" : String(text);
  };
  // The address of a section's link target.
  QK.target = function (link, context) {
    return link.to === "entry" ? QK.href(link.repository, "queue", { entry: link.entry })
      : link.to === "gate" ? QK.href(link.repository, "queue", { gate: link.gate, round: link.round })
      : link.to === "admission" ? QK.href(link.repository, "farm", { host: link.host, admission: link.admission })
      : link.to === "log" ? QK.logHref(context, link.repository, link.log)
      : link.to === "url" ? link.url : QK.href(link.repository, link.panel);
  };
  QK.linkTo = function (one, context) {
    return QK.h("a", { href: QK.target(one.link, context), target: one.link.to === "url" ? "_blank" : null,
      rel: one.link.to === "url" ? "noopener" : null }, QK.said(one.text));
  };
  // Entries as rows. hues, where every repository is shown, colors each one's tag.
  QK.entryRows = function (rows, context, hues) {
    const h = QK.h;
    return rows.map(row => h("li", null,
      h("span", { class: "pill " + row.state }, row.pill.text),
      h("span", null,
        h("a", { class: "entry-title ellipsis", href: QK.target(row.link, context) }, row.title),
        h("div", { class: "sub mono wrap" }, row.tag ? QK.tag(row.tag.repository, (hues || {})[row.tag.repository]) : null,
          row.facts.map(QK.said).filter(Boolean).join(" · "))),
      h("span", { class: "muted" }, QK.said(row.time))));
  };
  QK.facts = function (facts, context) {
    const h = QK.h;
    return h("dl", { class: "facts" }, facts.flatMap(one => [h("dt", { class: "muted" }, one.label),
      h("dd", { class: "wrap" }, one.link ? QK.linkTo(one, context) : QK.said(one.text))]));
  };
  // A run being tested as a card: a ring of how far it has gone (or a dashed one while it waits for a Mac), what and
  // where it is, the time it usually takes, and the entries it tests inside it.
  function tile(gate, context, hues, inside) {
    const h = QK.h, bar = gate.bar, now = Date.now() / 1000, said = bar ? QK.said(bar.text) : "", waiting = gate.state === "waiting";
    const ring = gate.environment ? h("span", { class: "environment-label" }, gate.environment.label)
      : bar && !waiting ? QK.ring(now - bar.from, bar.low, bar.high, said) : h("span", { class: "ring-wait", title: "Waiting for a Mac" }, "…");
    const over = bar && !waiting ? QK.over(now - bar.lateAt) : "";
    return h("div", { class: "run" + (waiting ? " waiting" : "") },
      ring, h("div", { class: "run-text" },
        h("a", { class: "top", href: QK.target(gate.link, context) },
          h("span", { class: "ellipsis" }, gate.mark ? [h("i", { class: "dot " + (hues[gate.mark] || "other") }), " "] : null, h("b", null, gate.title),
            h("span", { class: "muted" }, "  " + gate.facts.filter(fact => fact !== "gate").map(QK.said).join(" · "))),
          h("span", { class: "muted nowrap" }, QK.said(gate.time), " ›")),
        gate.environment ? h("div", { class: "sub wrap" }, QK.linkTo(gate.environment, context)) : null,
        bar && !waiting ? h("div", { class: "sub" + (over ? " warning" : "") }, said + (over ? " · " + over : "")) : null,
        inside));
  }
  // When an entry may land, or that it cannot be told with its brief reason (landingBrief), the whole on hover.
  QK.lands = function (row) {
    const h = QK.h, landing = row.landing;
    if (!landing) return h("span", { class: "lands muted" }, "–");
    if (typeof landing === "string" && landing.startsWith("unknown: "))
      return h("span", { class: "lands muted", title: landing.slice(9) }, "time unknown: " + (row.landingBrief || "can't tell yet"));
    return h("span", { class: "lands" }, "lands " + QK.said(landing).replace(/^about /, "").replace(" to ", "–"));
  };
  const SECTIONS = {
    // Whether the queues are healthy, then what they are doing, the forecast and the signs: the head of a hero card.
    verdict(found, context) {
      const h = QK.h, glyph = { ok: "✓", warning: "!", danger: "✕", unknown: "?", idle: "–" }, cast = found.forecast;
      if (!found.label) return [h("h1", null, found.level ? [h("span", { class: "dot " + found.level }), found.heading] : found.heading),
        found.text ? h("p", { class: "wrap" }, found.text) : null];
      const bar = cast && cast.bar;
      const share = bar && bar.from ? Math.min(100, Math.max(2, 100 * (Date.now() / 1000 - bar.from) / (bar.to - bar.from))) : null;
      return [
        h("div", { class: "status" },
          h("span", { class: "chip " + found.level }, h("span", { class: "dot" }), found.label),
          h("span", { class: "sub wrap" }, QK.said(found.summary))),
        h("p", { class: "verdict wrap" }, QK.said(found.text)),
        cast ? h("div", { class: "forecast" },
          h("span", { class: "sub" }, cast.heading),
          h("div", { class: "bar" }, share === null ? null : h("i", { class: bar.late ? "over" : null, width: Math.round(share) + "%" })),
          h("span", { class: "sub" }, QK.said(cast.text))) : null,
        // A quiet sign is left out: the verdict already says it.
        found.signs.some(one => !one.quiet) ? h("div", { class: "signs" }, found.signs.filter(one => !one.quiet).map(one =>
          h("a", { class: "sign " + one.level, href: QK.target(one.link, context), title: one.detail },
            h("span", { class: "glyph", "aria-label": one.level }, glyph[one.level]),
            h("b", null, one.title), h("span", { class: "sub" }, one.text)))) : null,
      ];
    },
    // What is open and needs someone: each row says what, where and when, and links to what acts on it. Its full
    // reason is behind a toggle that stays open across the page's redraw every two seconds.
    needs(found, context, hues) {
      const h = QK.h, GLYPH = { danger: "✕", warning: "!", notice: "≈" };
      const opened = context.state.why || (context.state.why = new Set());
      function why(row) {
        const element = h("details", { open: opened.has(row.id) }, h("summary", null, row.detail.heading), h("p", { class: "wrap" }, row.detail.text));
        element.addEventListener("toggle", () => { if (element.open) opened.add(row.id); else opened.delete(row.id); });
        return element;
      }
      return h("section", { class: "card attention", "aria-label": found.heading },
        h("h2", null, found.heading, h("span", { class: "muted" }, found.summary)),
        !found.rows.length && found.empty ? h("p", { class: "muted" }, found.empty) : null,
        h("ul", { class: "rows needs" }, found.rows.map(row => row.level === "notice"
          ? h("li", { class: "notice quiet" }, h("span", { class: "glyph", "aria-hidden": "true" }, "≈"),
            h("div", { class: "what head" }, h("b", null, row.title), row.tag ? QK.tag(row.tag.repository, hues && hues[row.tag.repository]) : null,
              h("span", { class: "mono ellipsis", title: row.text }, row.text), row.time ? h("span", { class: "sub" }, QK.said(row.time)) : null),
            h("span", { class: "acts" }, row.links.map(one => QK.linkTo(one, context))))
          : h("li", { class: row.level },
          h("span", { class: "glyph", "aria-hidden": "true" }, GLYPH[row.level] || "!"),
          h("div", { class: "what" },
            h("div", { class: "head" }, h("b", null, row.title), row.tag ? QK.tag(row.tag.repository, hues && hues[row.tag.repository]) : null,
              row.time ? h("span", { class: "sub" }, QK.said(row.time)) : null),
            row.text ? h("div", { class: row.wrap ? "text wrap" : "text ellipsis", title: row.text }, row.text) : null,
            row.reason ? h("div", { class: "reason sub" }, h("span", { class: "clamp", title: row.reason }, row.reason), row.detail ? why(row) : null) : null),
          h("span", { class: "acts" }, row.links.map(one => QK.linkTo(one, context)))))));
    },
    // Testing and Waiting, each a card: each run being tested with its ring and the entries it shows, each with when
    // it may land; then what waits, in order, with when it may land.
    lists(found, context, hues) {
      const h = QK.h;
      hues = hues || {};
      const testing = found.groups.find(group => group.id === "testing"), next = found.groups.find(group => group.id === "next");
      const entry = (row, place) => h("li", null,
        place ? h("span", { class: "place" }, place) : null,
        h("span", { class: "what" },
          h("a", { class: "entry-title ellipsis", href: QK.target(row.link, context), title: row.id }, row.title),
          (row.requests || []).map(text => h("div", { class: "sub wrap" }, text)),
          place && row.tag ? h("span", { class: "sub" }, QK.tag(row.tag.repository, hues[row.tag.repository]), " waiting " + QK.said(row.time)) : null),
        QK.lands(row));
      const shows = gate => testing.rows.filter(row => row.repository === gate.repository && gate.shows.includes(row.id));
      const loose = testing.rows.filter(row => !testing.gates.some(gate => gate.repository === row.repository && gate.shows.includes(row.id)));
      const card = (group, ...inside) => h("div", { class: "card queue" },
        h("h2", null, group.heading, group.summary ? h("span", { class: "muted" }, group.summary) : null), inside);
      return [
        card(testing, testing.notes.map(note => h("p", { class: "sub warning" }, QK.said(note))),
          testing.gates.length ? h("div", { class: "runs" }, testing.gates.map(gate =>
            tile(gate, context, hues, h("ul", { class: "rows run-entries" }, shows(gate).map(row => entry(row)))))) : null,
          loose.length ? h("ul", { class: "rows run-entries" }, loose.map(row => entry(row))) : null,
          !testing.gates.length && !loose.length && testing.empty ? h("p", { class: "sub" }, testing.empty) : null),
        card(next, next.rows.length ? h("ol", { class: "rows waiting-entries" }, next.rows.map((row, index) => entry(row, index + 1)))
          : h("p", { class: "sub" }, next.empty))];
    },
  };
  // The section of sections named id, drawn; nothing when there is none.
  QK.section = function (sections, id, context, hues) {
    const found = sections.find(one => one.id === id);
    return found ? SECTIONS[found.kind](found, context, hues) : null;
  };
  // An SVG element, set as QK.h sets an HTML one, with its children's arrays nested to any depth: its colors come from app.css by class, never from an attribute.
  QK.svg = function (tag, attributes, ...children) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes || {})) {
      if (value !== null && value !== undefined && value !== false) element.setAttribute(name, value);
    }
    for (const child of children.flat(Infinity)) {
      if (child !== null && child !== undefined && child !== false) element.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return element;
  };
  // A sparkline of values, oldest first: a line over a faint area, or bars with the newest drawn strongest. Its
  // color is its tone's (good, danger or none for the accent), and title is what a pointer over it is told.
  QK.spark = function (values, options = {}) {
    const svg = QK.svg, width = 200, height = 40, pad = 3, bars = !!options.bars;
    values = (values || []).filter(value => typeof value === "number");
    if (values.length < 2 || !values.some(Boolean)) return null;
    const top = Math.max(...values, options.floor || 0) || 1;
    const x = index => pad + index * (width - 2 * pad) / (values.length - (bars ? 0 : 1));
    const y = value => height - pad - value / top * (height - 2 * pad);
    const marks = bars
      ? values.map((value, index) => value ? svg("rect", { class: index === values.length - 1 ? "now" : null, x: x(index),
          y: y(value), width: Math.max(1, (width - 2 * pad) / values.length - 1.5), height: height - pad - y(value), rx: 1.5 }) : null)
      : (points => [svg("polygon", { class: "area", points: `${x(0)},${height - pad} ${points} ${x(values.length - 1)},${height - pad}` }),
          svg("polyline", { class: "line", points })])(values.map((value, index) => `${x(index)},${y(value)}`).join(" "));
    return svg("svg", { class: "spark " + (bars ? "bars " : "") + (options.tone || ""), viewBox: `0 0 ${width} ${height}`,
      preserveAspectRatio: "none", role: "img", "aria-label": options.title || null },
      options.title ? svg("title", null, options.title) : null,
      svg("line", { class: "base", x1: 0, x2: width, y1: height - pad, y2: height - pad }), marks);
  };
  // An arc of a circle from one angle to another, in radians clockwise from three o'clock, as a path's d.
  QK.arc = function (x, y, radius, from, to) {
    const at = angle => (x + radius * Math.cos(angle)).toFixed(2) + " " + (y + radius * Math.sin(angle)).toFixed(2);
    return `M${at(from)} A${radius} ${radius} 0 ${to - from > Math.PI ? 1 : 0} 1 ${at(to)}`;
  };
  // A donut of parts, each {label, value, tone}, its tone a class app.css colors; middle and caption are its center's.
  QK.donut = function (parts, middle, caption) {
    const svg = QK.svg, total = parts.reduce((sum, part) => sum + part.value, 0), shown = parts.filter(part => part.value);
    const gap = shown.length > 1 ? 0.03 : 0, TOP = -Math.PI / 2;
    let angle = TOP;
    return svg("svg", { class: "donut", viewBox: "0 0 120 120", role: "img", "aria-label": parts.map(part => part.label + " " + part.value).join(", ") },
      svg("circle", { class: "track", cx: 60, cy: 60, r: 48 }),
      shown.map(part => {
        const span = Math.min(part.value / total * 2 * Math.PI, 2 * Math.PI - 0.0001), from = angle;
        angle += span;
        return svg("path", { class: "part " + (part.tone || ""), d: QK.arc(60, 60, 48, from + gap, from + span - gap) },
          svg("title", null, part.label + ": " + part.value));
      }),
      svg("text", { class: "middle", x: 60, y: 62, "text-anchor": "middle" }, middle),
      svg("text", { class: "caption", x: 60, y: 79, "text-anchor": "middle" }, caption));
  };
  // A ring of how far a run has gone against the range it usually takes (low to high seconds), with a tick at the high
  // end: it fills to the tick, then on in amber, and is full and amber at half again past it. The middle says the
  // share of the high end, as a percentage. said is the range as text, the same words as the tile's.
  QK.ring = function (seconds, low, high, said) {
    const svg = QK.svg, TOP = -Math.PI / 2, scale = high * 1.5, at = value => TOP + Math.min(1, value / scale) * 2 * Math.PI * 0.9999;
    const tick = at(high), said_over = QK.over(seconds - high), over = said_over !== "", more = over ? " · " + said_over : "";
    return svg("svg", { class: "ring" + (over ? " over" : ""), viewBox: "0 0 64 64", role: "img",
      "aria-label": QK.span(seconds) + " so far. " + said + more },
      svg("title", null, QK.span(seconds) + " so far. " + said + more),
      svg("circle", { class: "track", cx: 32, cy: 32, r: 26 }),
      seconds > 0 ? svg("path", { class: "fill", d: QK.arc(32, 32, 26, TOP, at(Math.min(seconds, high))) }) : null,
      over ? svg("path", { class: "fill late", d: QK.arc(32, 32, 26, tick, at(seconds)) }) : null,
      svg("line", { class: "tick", x1: 32 + 20 * Math.cos(tick), y1: 32 + 20 * Math.sin(tick), x2: 32 + 31 * Math.cos(tick), y2: 32 + 31 * Math.sin(tick) }),
      svg("text", { x: 32, y: 36, "text-anchor": "middle" }, Math.round(100 * seconds / high) + "%"));
  };
  // A half-circle gauge of a share from 0 to 100, with the part past its limit shaded and a tick at the limit: amber
  // at or past the limit. caption is the line under the share.
  // over is the core's judgment that the share is at or over the limit (views.macs's overLimit).
  QK.gauge = function (share, limit, caption, over) {
    const svg = QK.svg, at = value => Math.PI + Math.max(0, Math.min(100, value)) / 100 * Math.PI * 0.9999;
    const hasLimit = typeof limit === "number";
    return svg("svg", { class: "gauge" + (over ? " over" : ""), viewBox: "0 0 150 92", role: "img",
      "aria-label": Math.round(share) + "% " + caption },
      svg("path", { class: "track", d: QK.arc(75, 78, 60, Math.PI, 2 * Math.PI - 0.0001) }),
      hasLimit ? svg("path", { class: "beyond", d: QK.arc(75, 78, 60, at(limit), 2 * Math.PI - 0.0001) }) : null,
      share > 0 ? svg("path", { class: "fill", d: QK.arc(75, 78, 60, Math.PI, at(Math.max(0.5, share))) }) : null,
      hasLimit ? svg("line", { class: "tick", x1: 75 + 50 * Math.cos(at(limit)), y1: 78 + 50 * Math.sin(at(limit)),
        x2: 75 + 70 * Math.cos(at(limit)), y2: 78 + 70 * Math.sin(at(limit)) }) : null,
      svg("text", { class: "middle", x: 75, y: 70, "text-anchor": "middle" }, Math.round(share) + "%"),
      svg("text", { class: "caption", x: 75, y: 89, "text-anchor": "middle" }, caption));
  };
  // Each name's hue, p1 to p12 in sorted order and "other" past twelve, so one name keeps its color across a page.
  QK.HUES = 12;
  QK.hues = function (names) {
    const hues = {};
    [...new Set(names.filter(Boolean))].sort((a, b) => a.localeCompare(b)).forEach((name, index) => { hues[name] = index < QK.HUES ? "p" + (index + 1) : "other"; });
    return hues;
  };
  // A number tile: its label, its value, and the sparkline and caption beneath it when there is a trend to draw.
  // change, when given, is a chip beside the value: {text, tone} with tone good, bad or flat.
  QK.number = function (label, value, chart, caption, change) {
    return QK.h("div", { class: "number" }, QK.h("span", { class: "label" }, label,
      change ? QK.h("span", { class: "change " + (change.tone || "flat"), title: change.title || null }, change.text) : null),
      QK.h("b", null, value),
      chart || null, chart && caption ? QK.h("span", { class: "sub" }, caption) : null);
  };
  // The queue's overview numbers, as Queue and Home show them, each with the last day's trend behind it.
  QK.overview = function (counts, trend) {
    trend = trend || {};
    const gates = trend.gateSeconds || [], hourly = "per hour, last 24 h";
    return QK.h("div", { class: "numbers" },
      QK.number("In the queue", counts.waiting, QK.spark(trend.waiting, { title: "Entries waiting at the end of each hour, last 24 hours" }), "last 24 h"),
      QK.number("Landed today", counts.landed, QK.spark(trend.landed, { bars: true, tone: "good", title: "Entries landed each hour, last 24 hours" }), hourly),
      QK.number("Came back today", counts.cameBack, QK.spark(trend.cameBack, { bars: true, tone: "danger", floor: 3,
        title: "Entries that came back each hour, last 24 hours" }), hourly),
      QK.number("Median gate", typeof trend.medianGateSeconds === "number" ? QK.span(trend.medianGateSeconds) : "–",
        QK.spark(gates, { title: "Seconds of each passing gate run, oldest first" }), "last " + QK.count(gates.length, "passing run")));
  };
  // A section folded under its heading until opened; the browser remembers the choice by name.
  QK.fold = function (name, heading, note, ...children) {
    let open = false;
    try { open = localStorage.getItem("qk-fold-" + name) === "open"; } catch (error) { /* no storage */ }
    if (new URLSearchParams(location.search).get(name) === "open") open = true;
    const element = QK.h("details", { class: "fold", open }, QK.h("summary", null, heading, QK.h("span", { class: "muted" }, note)), ...children);
    element.addEventListener("toggle", () => { try { localStorage.setItem("qk-fold-" + name, element.open ? "open" : "closed"); } catch (error) { /* no storage */ } });
    return element;
  };
  QK.fill = function (element, ...children) { element.replaceChildren(...children.flat(Infinity).filter(Boolean)); };
  QK.span = function (seconds) {
    seconds = Math.max(0, Math.round(seconds || 0));
    for (const [unit, size, below, part] of [["d", 86400, "h", 3600], ["h", 3600, "m", 60], ["m", 60, "s", 1]]) {
      if (seconds >= size) return Math.floor(seconds / size) + unit + " " + Math.floor(seconds % size / part) + below;
    }
    return seconds + "s";
  };
  // An estimate to the nearest minute, a tie down, as the server says one (lane_timing.estimate_words): <1m, 12m, 1h 5m.
  QK.estimate = function (seconds) {
    const whole = Math.max(0, Math.ceil(seconds / 60 - 0.5));
    if (whole < 1) return "<1m";
    if (whole < 60) return whole + "m";
    return Math.floor(whole / 60) + "h" + (whole % 60 ? " " + (whole % 60) + "m" : "");
  };
  // How far past an estimate's high end a run is, "2m over", or "" until that rounds to a minute.
  QK.over = function (seconds) {
    return Math.max(0, Math.ceil(seconds / 60 - 0.5)) >= 1 ? QK.estimate(seconds) + " over" : "";
  };
  QK.since = function (at) { return typeof at === "number" ? QK.span(Date.now() / 1000 - at) : ""; };
  QK.ago = function (at) { return typeof at === "number" ? QK.since(at) + " ago" : ""; };
  // How long ago, in its largest unit alone and at least a minute: 3m ago, 2h ago, 1d ago.
  QK.roughly = function (at) {
    if (typeof at !== "number") return "";
    const minutes = Math.max(1, Math.round((Date.now() / 1000 - at) / 60));
    return minutes < 60 ? minutes + "m ago" : minutes < 1440 ? Math.round(minutes / 60) + "h ago" : Math.round(minutes / 1440) + "d ago";
  };
  QK.clock = function (at) {
    if (typeof at !== "number") return "";
    const when = new Date(at * 1000), today = new Date().toDateString() === when.toDateString();
    const time = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
    return today ? time : when.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + time;
  };
  QK.count = function (number, noun, plural) { return number + " " + (number === 1 ? noun : plural || noun + "s"); };
  QK.size = function (bytes) {
    return bytes < 1024 ? bytes + " B" : bytes < 1048576 ? (bytes / 1024).toFixed(0) + " KB"
      : bytes < 1073741824 ? (bytes / 1048576).toFixed(1) + " MB" : (bytes / 1073741824).toFixed(1) + " GB";
  };
  // A tab's address: one repository's, or every repository's when repository is null, / for their Queue.
  QK.href = function (repository, tab, query) {
    const text = query ? new URLSearchParams(query).toString() : "";
    if (!repository && tab === "queue" && !text) return "/";
    return (repository ? "/r/" + encodeURIComponent(repository) + "/" : "/all/") + tab + (text ? "?" + text : "");
  };
  // A log's address in the Logs tab where the page is: one repository's, or every repository's, where a log is
  // named with its repository's name too.
  QK.logHref = function (context, repository, name) {
    return context.repository ? QK.href(context.repository, "logs", { name }) : QK.href(null, "logs", { repository, name });
  };
  // Each repository's hue, by the header's list, so that a repository keeps its color from tab to tab.
  QK.repositoryHues = function (names) {
    return QK.hues([...state.repositories.map(one => one.name), ...(names || [])]);
  };
  // A repository's name as a small tag in its hue, linking to its own Queue.
  QK.tag = function (repository, hue, extra, title) {
    return QK.h("a", { class: "tag", href: QK.href(repository, "queue"), title: title || "Only " + repository },
      QK.h("i", { class: "dot " + (hue || "other") }), repository, extra ? QK.h("span", { class: "good" }, extra) : null);
  };
  QK.panel = function (name, panel) { QK.panels[name] = panel; };
  QK.go = function (href, replace) {
    history[replace ? "replaceState" : "pushState"](null, "", href);
    show();
  };

  // The commit the server serves: one that moved, as when the server restarted itself on new code, reloads the page,
  // so that its scripts and styles are the server's.
  let served = null;
  async function ask(path) {
    const response = await fetch(path, { cache: "no-store" });
    const commit = response.headers.get("X-Queuekeeper-Commit");
    if (commit && served && commit !== served) location.reload();
    if (commit) served = commit;
    const found = await response.json().catch(() => ({ error: "the server's answer could not be read" }));
    if (!response.ok) throw new Error(found.error || "the server answered " + response.status);
    return found;
  }

  function route() {
    const parts = location.pathname.split("/").filter(Boolean).map(decodeURIComponent);
    const query = Object.fromEntries(new URLSearchParams(location.search));
    const tab = name => name === "home" || !name ? "queue" : name;
    if (parts[0] === "r" && parts[1]) return { repository: parts[1], tab: tab(parts[2]), query };
    return { repository: null, tab: tab(parts[0] === "all" ? parts[1] : null), query };
  }
  // The panels that can be shown where the route is: every panel for one repository, those that draw every repository
  // for all; and of them, those with a tab, a page such as Logs being reached from the others' links instead.
  function shown(current) { return state.panels.filter(panel => current.repository || panel.everywhere); }
  function tabbed(current) { return shown(current).filter(panel => panel.tab !== false); }

  function live(ok) {
    const element = document.getElementById("live");
    QK.fill(element, QK.h("span", { class: "dot " + (ok ? "active" : "danger") }), ok ? " Live" : " The server is not answering");
  }

  // The picker keeps the tab: All repositories shows every repository's, a repository's name that one's alone.
  function header() {
    const picker = document.getElementById("repository"), tabs = document.getElementById("tabs"), current = state.route;
    picker.hidden = !state.repositories.length && !current.repository;
    const marks = { active: "● ", warning: "▲ ", danger: "▲ ", idle: "" };
    const names = state.repositories.map(one => one.name);
    if (current.repository && !names.includes(current.repository)) names.push(current.repository);
    QK.fill(picker, QK.h("option", { value: "" }, "All repositories"), names.map(name => {
      const one = state.repositories.find(found => found.name === name) || {};
      return QK.h("option", { value: name, selected: name === current.repository }, (marks[one.level] || "") + name);
    }));
    picker.value = current.repository || "";
    picker.onchange = () => {
      const to = picker.value || null, kept = shown({ repository: to }).some(panel => panel.name === current.tab);
      QK.go(QK.href(to, kept ? current.tab : "queue"));
    };
    // A page without a tab is under Activity, whose rounds lead to it.
    const under = tabbed(current).some(panel => panel.name === current.tab) ? current.tab : current.tab === "logs" ? "activity" : null;
    QK.fill(tabs, tabbed(current).map(panel => QK.h("a", {
      href: QK.href(current.repository, panel.name), class: panel.name === under ? "on" : null,
      "aria-current": panel.name === current.tab ? "page" : null }, panel.title)));
    document.title = (current.repository || "All repositories") + " · Queuekeeper";
  }

  function script(name) {
    if (!state.scripts[name]) {
      state.scripts[name] = new Promise((resolve, reject) => {
        const element = QK.h("script", { src: "/panels/" + encodeURIComponent(name) + ".js" });
        element.onload = resolve;
        // A script that does not load is asked for again next time; the server is likely not answering.
        element.onerror = () => { delete state.scripts[name]; element.remove(); reject(Object.assign(new Error("its script did not load"), { down: true })); };
        document.head.append(element);
      });
    }
    return state.scripts[name];
  }

  function fault(title, error) {
    clearInterval(state.ticking);
    QK.fill(main, QK.h("div", { class: "card" }, QK.h("h2", null, title),
      QK.h("p", { class: "danger wrap" }, String(error && error.message || error))));
  }

  function selecting() {
    const selection = document.getSelection();
    return selection && !selection.isCollapsed && main.contains(selection.anchorNode);
  }

  function none() {
    clearInterval(state.ticking);
    QK.fill(main, QK.h("div", { class: "card hero" }, QK.h("h1", null, "No repository yet"),
      QK.h("p", null, "Queue a commit with qk land, or start qk dashboard inside a repository.")));
  }

  // While the tab's first answer is awaited: the tab's shape in empty cards, and a line that says what the page is
  // asking for and how long it has waited, so that a slow server reads as slow rather than as stuck.
  const SHAPES = { queue: ["tall", "medium", "tall", "medium"], farm: ["pair", "medium"], history: ["medium", "tall", "medium"],
    activity: ["short", "tall", "tall"], logs: ["short", "tall"] };
  function waiting(current) {
    const title = (state.panels.find(panel => panel.name === current.tab) || {}).title || "this tab";
    const said = QK.h("p", { class: "sub waiting", role: "status" });
    const began = Date.now();
    function update() {
      const seconds = Math.floor((Date.now() - began) / 1000);
      said.textContent = state.down
        ? "The server is not answering. Trying again every " + QK.POLL / 1000 + " seconds" + (seconds ? " (" + seconds + " s so far)" : "") + "."
        : "Asking the server for " + (current.repository ? current.repository + "'s " : "every repository's ") + title + "…"
          + (seconds ? " " + seconds + " s" : "") + (seconds >= 10 ? ". The server is slow to answer; the Mac it runs on may be busy." : "");
    }
    update();
    clearInterval(state.ticking);
    state.ticking = setInterval(update, 1000);
    QK.fill(main, said, (SHAPES[current.tab] || ["medium", "tall"]).map(shape => shape === "pair"
      ? QK.h("div", { class: "skeleton-pair" }, QK.h("div", { class: "card skeleton tall" }), QK.h("div", { class: "card skeleton tall" }))
      : QK.h("div", { class: "card skeleton " + shape })));
  }

  async function tick(generation) {
    const current = state.route, context = state.context;
    try {
      // The repositories and the tab's data are asked for at once, so a slow list holds back nothing else.
      const listed = ask("/api/repositories").then(found => {
        if (generation !== state.generation) return found;
        state.repositories = found;
        state.down = false;
        live(true);
        header();
        return found;
      });
      listed.catch(() => {});
      const known = shown(current).find(panel => panel.name === current.tab);
      if (!known) return fault("No such section", "This dashboard has no section named " + current.tab + ".");
      if (known.error) return fault(known.title, "This panel did not load: " + known.error);
      await script(current.tab);
      const panel = QK.panels[current.tab];
      if (!panel) throw new Error("its script defined no panel");
      const query = panel.query ? panel.query(context) : current.query;
      const data = await ask((current.repository ? "/api/r/" + encodeURIComponent(current.repository) : "/api/all")
        + "/panel/" + encodeURIComponent(current.tab) + "?" + new URLSearchParams(query || {}));
      if (generation !== state.generation || (selecting() && !context.fresh)) return;
      if (!current.repository && !(await listed).length) { clearInterval(state.ticking); return none(); }
      if (generation !== state.generation) return;
      clearInterval(state.ticking);
      panel.render(main, data, context);
      context.fresh = false;
    } catch (error) {
      if (generation !== state.generation) return;
      if (error instanceof TypeError || error.down) {
        live(false);
        state.down = true;
        if (context && context.fresh && !main.querySelector(".waiting")) waiting(current);
      }
      else { clearInterval(state.ticking); fault((state.panels.find(panel => panel.name === current.tab) || {}).title || "Queuekeeper", error); }
      if (context) context.fresh = true;
    }
  }

  function show() {
    clearTimeout(state.timer);
    const generation = ++state.generation;
    state.route = route();
    state.context = { repository: state.route.repository, tab: state.route.tab, query: state.route.query, state: {},
      fresh: true, refresh: () => { if (generation === state.generation) { clearTimeout(state.timer); loop(); } } };
    waiting(state.route);
    header();
    async function loop() {
      await tick(generation);
      if (generation === state.generation) state.timer = setTimeout(loop, QK.POLL);
    }
    loop();
  }

  document.addEventListener("click", event => {
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const href = link.getAttribute("href");
    if (href !== "/" && !href.startsWith("/r/") && !href.startsWith("/all/")) return;
    event.preventDefault();
    QK.go(href);
  });
  window.addEventListener("popstate", show);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && state.context) state.context.refresh(); });

  ask("/api/panels").then(found => { state.panels = found; show(); }, error => { live(false); fault("Queuekeeper", error); });
})();
