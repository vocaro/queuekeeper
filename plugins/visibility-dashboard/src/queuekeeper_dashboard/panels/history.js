QK.panel("history", {
  // The period the reader picked, 7 or 30 days, which history.py's present sets against the one before.
  query(context) { return context.state.span ? { span: String(context.state.span) } : {}; },
  // Draws what history.py's present says: every figure, judgment and word is its; this lays them out. For one
  // repository, or for every repository at once (context.repository null), where each row names its repository.
  render(element, data, context) {
    const h = QK.h, svg = QK.svg, all = !context.repository;
    const hues = all ? QK.repositoryHues((data.repositories || []).map(one => one.name)) : {};
    const tag = name => all && name ? h("span", { class: "tag" }, h("i", { class: "dot " + (hues[name] || "other") }), name) : null;
    const chip = found => found ? h("span", { class: "change " + found.tone, title: found.title }, found.text) : null;
    // Today's lane runs as bars on a lane per Mac, a bar opening its log. Where every repository is shown, a bar
    // takes its repository's hue, a failure outlined red and a run left unmeasured outlined dashed; the toggle
    // colors them by how they ended instead (byRepository).
    const byRepository = all && context.state.laneColor !== "status";
    function swimlanes() {
      const runs = data.runs.rows, macs = data.runs.macs;
      if (!runs.length) return h("p", { class: "sub" }, data.runs.empty);
      const first = Math.min(...runs.map(run => run.began)), last = Math.max(Date.now() / 1000, ...runs.map(run => run.ended));
      const from = Math.floor(first / 3600) * 3600, to = Math.ceil(last / 3600) * 3600, hours = Math.max(1, (to - from) / 3600);
      const W = 960, left = 170, lane = 34, H = macs.length * lane + 26, x = at => left + (at - from) / (to - from) * (W - left - 8);
      const step = hours > 12 ? 3 : hours > 6 ? 2 : 1;
      return h("div", { class: "chart-scroll" }, svg("svg", { class: "swim", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": data.runs.label },
        Array.from({ length: hours + 1 }, (_, index) => from + index * 3600).map((at, index) => [
          svg("line", { class: "grid", x1: x(at), x2: x(at), y1: 2, y2: H - 20 }),
          // The last hour's label ends at its line, since centered on it half would fall past the chart's edge.
          index % step ? null : svg("text", { class: "axis", x: x(at), y: H - 5, "text-anchor": index === hours ? "end" : "middle" },
            new Date(at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false }))]),
        macs.map((mac, row) => [svg("text", { class: "name", x: 0, y: row * lane + 21 }, mac.length > 22 ? mac.slice(0, 21) + "…" : mac, svg("title", null, mac)),
          runs.filter(run => run.mac === mac).map(run => {
            const kind = byRepository ? "repo " + (hues[run.repository] || "other") + (run.outcome === "passed" ? "" : " " + run.tone) : run.tone;
            const bar = svg("rect", { class: "run " + kind + (run.main ? "" : " minor"), x: x(run.began), y: row * lane + 8 + (run.main ? 0 : 5),
              width: Math.max(2, x(run.ended) - x(run.began)), height: run.main ? 18 : 8, rx: 3 }, svg("title", null, QK.said(run.title)));
            return run.log ? svg("a", { href: QK.logHref(context, run.repository, run.log) }, bar) : bar;
          })])));
    }
    // Landings by day and hour, a darker cell for more.
    function heatmap() {
      const days = data.landings;
      if (!days.length) return h("p", { class: "sub" }, data.landingsEmpty);
      const most = Math.max(1, ...days.flatMap(day => day.hours)), cell = 22, left = 54, W = left + 24 * cell, H = days.length * cell + 18;
      return svg("svg", { class: "heat", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Landings by day and hour" },
        days.map((day, row) => [svg("text", { class: "axis", x: 0, y: row * cell + 15 },
          new Date(day.day * 1000).toLocaleDateString([], { weekday: "short", day: "numeric" })),
          day.hours.map((count, hour) => svg("rect", { class: "cell" + (count ? " level" + Math.min(4, Math.ceil(4 * count / most)) : ""),
            x: left + hour * cell + 1, y: row * cell + 1, width: cell - 3, height: cell - 3, rx: 3 }, svg("title", null, day.titles[hour])))]),
        [0, 6, 12, 18, 23].map(hour => svg("text", { class: "axis", x: left + hour * cell + cell / 2, y: H - 2, "text-anchor": "middle" },
          String(hour).padStart(2, "0"))));
    }
    // How long passing gates take, as bins with the median marked.
    function durations() {
      const found = data.durations;
      if (!found.bins) return h("p", { class: "sub" }, found.empty);
      const bins = found.bins, width = found.width, low = found.low, most = Math.max(...bins.map(bin => bin.count));
      const W = 480, H = 150, pad = 20, slot = (W - 8) / bins.length;
      const x = value => 4 + (value - low) / (bins.length * width) * (W - 8), y = count => H - pad - count / most * (H - pad - 14);
      return svg("svg", { class: "hist", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": found.label },
        bins.map(bin => svg("rect", { class: "bin", x: x(bin.from) + 1, y: y(bin.count), width: Math.max(1, slot - 3), height: H - pad - y(bin.count), rx: 2 },
          svg("title", null, bin.title))),
        svg("line", { class: "base", x1: 0, x2: W, y1: H - pad, y2: H - pad }),
        svg("line", { class: "median", x1: x(found.middle / 60), x2: x(found.middle / 60), y1: 4, y2: H - pad }),
        svg("text", { class: "axis strong", x: Math.min(W - 70, x(found.middle / 60) + 4), y: 12 }, found.said),
        bins.filter((_, index) => index % Math.ceil(bins.length / 6) === 0).map(bin =>
          svg("text", { class: "axis", x: x(bin.from), y: H - 5 }, bin.from + "m")));
    }
    // Each lane's timing baseline on this Mac beside its recent passing runs, oldest first: its p90 as a solid line,
    // its fail threshold, when it has one in force, as a dashed red one, and where its history was marked stale as a
    // dashed upright; every run the baseline leaves out is faded.
    function baselines() {
      const lanes = data.lanes;
      if (!lanes.length) return h("p", { class: "sub" }, data.lanesEmpty);
      const W = 360, H = 64, pad = 5;
      function plot(one) {
        const runs = one.points, found = one.baseline;
        if (!runs.length) return h("span", { class: "sub" }, one.empty);
        // The scale spans the runs and the lines, with room around them, so that a lane's spread shows.
        const values = [...runs.map(run => run.seconds), ...(found ? [found.p90] : []), ...(one.failSeconds ? [one.failSeconds] : [])];
        const most = Math.max(...values), least = Math.min(...values), room = Math.max(0.1 * (most - least), 0.05 * most, 1);
        const top = most + room, bottom = Math.max(0, least - room);
        const step = (W - 2 * pad) / Math.max(1, runs.length - 1), x = index => runs.length > 1 ? pad + index * step : W / 2;
        const y = seconds => H - pad - (seconds - bottom) / (top - bottom) * (H - 2 * pad);
        const after = one.staleSince ? runs.findIndex(run => run.at > one.staleSince) : -1;
        const stale = !one.staleSince || runs[0].at > one.staleSince ? null : after < 0 ? W - pad / 2 : x(after) - step / 2;
        return svg("svg", { class: "lane-plot", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": one.label },
          svg("line", { class: "base", x1: 0, x2: W, y1: H - pad, y2: H - pad }),
          stale === null ? null : svg("line", { class: "stale", x1: stale, x2: stale, y1: 0, y2: H }, svg("title", null, QK.said(one.stale))),
          runs.map((run, index) => svg("circle", { class: "run" + (run.counted ? "" : " old"), cx: x(index), cy: y(run.seconds), r: 3 },
            svg("title", null, QK.said(run.title)))),
          found ? svg("line", { class: "p90", x1: 0, x2: W, y1: y(found.p90), y2: y(found.p90) }, svg("title", null, one.said.p90Title)) : null,
          one.failSeconds ? svg("line", { class: "fail", x1: 0, x2: W, y1: y(one.failSeconds), y2: y(one.failSeconds) },
            svg("title", null, one.failing.title)) : null);
      }
      return h("div", null, h("div", { class: "chart-scroll" }, h("table", { class: "repo-table lane-table" },
        h("thead", null, h("tr", null, ["Lane", "Baseline", "Fails past"].map(name => h("th", null, name)), h("th", { class: "strip-head" }, "Recent passing runs"))),
        h("tbody", null, lanes.map(one => h("tr", null,
          h("td", null, all ? tag(one.repository) : null, all ? " " : null, h("b", null, one.lane)),
          h("td", { class: "said" }, one.said.p90 ? ["p90 ", h("b", null, one.said.p90), h("span", { class: "muted" }, one.said.rest)]
            : h("span", { class: "muted" }, one.said.none),
            one.stale ? h("div", { class: "sub" }, QK.said(one.stale)) : null),
          h("td", null, !one.failing ? "–" : one.failing.value ? [h("b", null, one.failing.value), h("span", { class: "muted" }, one.failing.rest)]
            : h("span", { class: "muted", title: one.failing.title }, one.failing.pending)),
          h("td", { class: "strip-cell" }, plot(one))))))),
        h("div", { class: "legend sub" }, h("span", null, h("i", { class: "key p90-line" }), "p90"), h("span", null, h("i", { class: "key fail-line" }), "fail threshold"),
          h("span", null, h("i", { class: "key stale-line" }), "marked stale"), h("span", null, h("i", { class: "key old-run" }), "faded: not in the baseline"),
          h("span", null, data.lanesNote)));
    }
    // Each repository's day beside yesterday's to this time.
    function repositories() {
      return h("div", { class: "chart-scroll" }, h("table", { class: "repo-table" },
        h("thead", null, h("tr", null, ["Repository", "Landed", "Came back", "Flaky", "Rounds", "Median gate"].map(name => h("th", null, name)))),
        h("tbody", null, data.repositories.map(one => one.error ? h("tr", null, h("td", null, tag(one.name)), h("td", { class: "warning wrap", colspan: 6 }, one.said))
          : h("tr", null, h("td", null, h("a", { href: QK.href(one.name, "history") }, tag(one.name))),
            h("td", null, h("b", null, one.today.landed), " ", chip(one.landedChange)),
            h("td", { class: one.today.cameBack ? "danger" : null }, one.today.cameBack),
            h("td", null, one.today.flaky), h("td", null, one.today.rounds), h("td", null, one.medianGate))))));
    }
    // The last 7 or 30 days, each measure against the same number of days before.
    function period() {
      const found = data.period;
      return h("div", { class: "card" },
        h("h2", null, h("span", null, found.heading, h("span", { class: "muted" }, found.note)),
          h("span", { class: "segmented", role: "group", "aria-label": "Period" }, found.spans.map(length => h("button", { type: "button",
            "aria-pressed": String(found.span === length), onclick: () => { context.state.span = length; context.refresh(); } }, length + " days")))),
        h("div", { class: "numbers" }, found.numbers.map(one => QK.number(one.label, one.value,
          QK.spark(one.chart.values, { bars: one.chart.bars, tone: one.chart.tone, title: one.chart.title }), one.caption, one.change))));
    }

    const runs = data.runs.rows;
    QK.fill(element,
      period(),
      all ? h("div", { class: "card" }, h("h2", null, "By repository", h("span", { class: "muted" }, "Today, against yesterday at this time")),
        repositories()) : null,
      h("div", { class: "card" }, h("h2", null, "Lane runs", all ? h("span", { class: "chips", role: "group", "aria-label": "Color the runs by" },
          [["repository", "By repository"], ["status", "By result"]].map(([value, label]) => h("button", { type: "button",
            "aria-pressed": String((value === "repository") === byRepository),
            onclick: () => { context.state.laneColor = value; context.refresh(); } }, label)))
          : h("span", { class: "muted" }, "Today, by Mac")), swimlanes(),
        runs.length ? h("div", { class: "legend sub" }, byRepository
          ? data.runs.repositories.map(name => h("span", null, h("i", { class: "dot " + (hues[name] || "other") }), name)).concat(
              h("span", null, h("i", { class: "key failed" }), "failed"), h("span", null, h("i", { class: "key unmeasured" }), "unmeasured"))
          : [h("span", null, h("i", { class: "dot good" }), "passed"),
          h("span", null, h("i", { class: "dot danger" }), "failed"), h("span", null, h("i", { class: "dot unknown" }), "unmeasured")],
          h("span", null, "Today, by Mac. Thin bars are lanes other than the gate." + (all ? " Every repository's runs share their Macs." : "") + " A bar opens its log.")) : null),
      all ? null : h("div", { class: "card" }, h("h2", null, "Gate duration", h("span", { class: "muted" }, data.durations.note)), durations()),
      // Lane timing is for digging into a lane's baseline: folded until opened, which the browser remembers.
      QK.fold("lane-timing", "Lane timing", "Each lane's baseline on each Mac",
      h("div", { class: "card" }, h("h2", null, "Lane timing", h("span", { class: "muted" }, "Each lane's baseline on this Mac against its recent passing runs")), baselines())));
  },
});
