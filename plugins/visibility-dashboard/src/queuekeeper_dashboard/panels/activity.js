QK.panel("activity", {
  // A page of the feed asks for more rounds than the last when the reader asks for older ones.
  query(context) { return context.state.rounds ? { rounds: String(context.state.rounds) } : {}; },
  // What the queue did, newest first, as the server says it (activity.present): a row for each round with its pills,
  // each entry and a chip for each lane, and a line for each hold and resume; for one repository, or for every
  // repository at once (context.repository null), where each row names its repository. The page keeps only what
  // the reader chose: which rows to show, what they searched for, and which whys are open.
  render(element, data, context) {
    const h = QK.h, state = context.state, all = !context.repository;
    const hues = all ? QK.repositoryHues([...new Set(data.feed.map(one => one.repository).filter(Boolean))]) : {};
    const show = state.show || "everything", search = (state.search || "").toLowerCase();
    const shown = data.feed.filter(one => one.kind === "notice" ? show === "everything" && !search
      : (show === "everything" || one[show]) && (!search || one.find.includes(search)));
    const hhmm = at => at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
    function chip(found) {
      const inside = [found.label, found.after ? h("span", { class: "muted" }, found.after) : null];
      return found.link ? h("a", { class: "lanechip " + found.tone, title: found.title, href: QK.target(found.link, context) }, inside)
        : h("span", { class: "lanechip " + found.tone, title: found.title }, inside);
    }
    // The whole of why an entry came back, behind a toggle that stays open across the page's redraw.
    const opened = state.why || (state.why = new Set());
    function whyToggle(one, entry) {
      const key = (one.repository || "") + "\n" + one.round + "\n" + entry.id;
      const element = h("details", { open: opened.has(key) }, h("summary", null, "Why"), h("p", { class: "wrap" }, entry.whole));
      element.addEventListener("toggle", () => { if (element.open) opened.add(key); else opened.delete(key); });
      return element;
    }
    function round(one) {
      const at = new Date(one.time * 1000);
      return h("li", { class: "round" + (one.back ? " back" : "") },
        h("span", { class: "time", title: at.toLocaleString() }, hhmm(at)),
        h("div", { class: "body" },
          h("div", { class: "top" }, all ? QK.tag(one.repository, hues[one.repository]) : null,
            one.pills.map(pill => h("span", { class: "pill " + pill.tone }, pill.text)),
            one.together ? h("span", { class: "sub" }, one.together) : null,
            one.landedAs ? h("span", { class: "mono muted" }, one.landedAs) : null),
          h("ul", { class: "what" }, one.entries.map(entry => h("li", null,
            entry.pill ? h("span", { class: "pill " + entry.pill.tone }, entry.pill.text) : null,
            h("a", { class: "subject", href: QK.target(entry.link, context) }, entry.title),
            entry.branch ? h("span", { class: "sub mono" }, entry.branch) : null,
            entry.said ? h("div", { class: "why" }, entry.said, entry.whole ? whyToggle(one, entry) : null) : null))),
          one.flaky.length ? h("div", { class: "flaky sub" }, one.flaky.map(found => h("div", { class: "wrap" }, "≈ flaky: ", h("span", { class: "mono" }, found.test),
            found.issueLink ? [" · ", h("a", { href: QK.target(found.issueLink.link, context), target: "_blank", rel: "noopener" }, found.issueLink.text)] : null))) : null,
          one.chips.length ? h("div", { class: "lanechips" }, one.chips.map(chip)) : null));
    }
    // A heading for each day, by the reader's clock.
    let day = null;
    const rows = [];
    for (const one of shown) {
      const at = new Date(one.time * 1000), heading = at.toDateString();
      if (heading !== day) {
        day = heading;
        const today = new Date().toDateString(), yesterday = new Date(Date.now() - 86400000).toDateString();
        rows.push(h("li", { class: "day label" }, heading === today ? "Today" : heading === yesterday ? "Yesterday"
          : at.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" })));
      }
      rows.push(one.kind === "round" ? round(one) : h("li", { class: "notice-row " + one.level },
        h("span", { class: "time" }, hhmm(at)),
        h("span", { class: "wrap" }, all ? [QK.tag(one.repository, hues[one.repository]), " "] : null, one.text)));
    }
    // The filters are built once, so a redraw every two seconds keeps the search box's focus and caret.
    if (!state.built) {
      state.built = true;
      state.feed = h("div");
      const search = h("input", { type: "search", id: "activity-search", "aria-label": "Find in the activity",
        placeholder: "Find a subject, branch, commit, lane or test",
        oninput: () => { clearTimeout(state.typing); state.typing = setTimeout(() => { state.search = search.value.trim(); context.refresh(); }, 250); } });
      const buttons = data.filters.map(({ value, label }) =>
        h("button", { type: "button", "aria-pressed": String(value === "everything"), onclick: () => {
          state.show = value;
          buttons.forEach(button => button.setAttribute("aria-pressed", String(button === buttons.find(one => one.dataset.value === value))));
          context.refresh();
        }, "data-value": value }, label));
      QK.fill(element, h("div", { class: "card activity" },
        h("div", { class: "filters" }, h("span", { class: "segmented", role: "group", "aria-label": "Show" }, buttons), search), state.feed));
    }
    QK.fill(state.feed,
      data.unreadSaid.map(text => h("p", { class: "warning sub" }, text)),
      rows.length ? h("ul", { class: "feed" }, rows) : h("p", { class: "sub" }, data.empty || data.noMatch),
      data.older ? h("button", { type: "button", class: "more", onclick: () => { state.rounds = data.older.rounds; context.refresh(); } }, data.older.text) : null);
  },
});
