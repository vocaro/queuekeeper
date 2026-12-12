const queue = document.querySelector("#queue");
const status = document.querySelector("#status");
const scope = document.querySelector("#scope");
const binding = document.querySelector("#binding");
const chat = document.querySelector("#chat");
const EVERY = 10_000;
const TOOL = "show_queue";
const folds = new Map();
let connected = false;
let nextId = 2;
let pending;
let reading;
let chosenChat = "";
let hostChat = "";
let connectRequested = false;
let refreshAgain = false;
let timer;

function send(message) {
  window.parent.postMessage({jsonrpc: "2.0", ...message}, "*");
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function clock(date) {
  return date.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
}

function span(seconds) {
  const left = Math.max(0, Math.round(seconds));
  for (const [unit, size, below, part] of [["d", 86400, "h", 3600], ["h", 3600, "m", 60], ["m", 60, "s", 1]]) {
    if (left >= size) return `${Math.floor(left / size)}${unit} ${Math.floor((left % size) / part)}${below}`;
  }
  return `${left}s`;
}

function said(value, now) {
  if (!value) return "";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(one => said(one, now)).join("");
  const {at, as} = value;
  const elapsed = Math.max(0, now - at);
  if (as === "since") return span(elapsed);
  if (as === "ago") return `${span(elapsed)} ago`;
  if (as === "roughly") return `${span(elapsed).split(" ")[0]} ago`;
  const date = new Date(at * 1000);
  const time = as === "clock" ? date.toLocaleTimeString() : clock(date);
  return as === "time" || date.toDateString() === new Date(now * 1000).toDateString()
    ? time : `${date.toLocaleDateString([], {month: "short", day: "numeric"})} ${time}`;
}

function estimate(seconds) {
  const minutes = Math.max(0, Math.ceil(seconds / 60 - .5));
  if (!minutes) return "<1m";
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h${minutes % 60 ? ` ${minutes % 60}m` : ""}`;
}

function bar(done, low = 0, high = 0, label = "") {
  const track = element("div", "", "bar");
  track.setAttribute("role", "img");
  track.setAttribute("aria-label", label);
  const band = element("span", "", "band");
  band.style.left = `${low}%`;
  band.style.width = `${Math.max(0, high - low)}%`;
  const fill = element("span", "", "filled");
  fill.style.width = `${Math.max(0, Math.min(100, done))}%`;
  track.append(band, fill);
  return track;
}

function card(title, tone) {
  const node = element("div", "", "card");
  if (tone) node.dataset.tone = tone;
  node.append(element("strong", title));
  return node;
}

function folded(id, title, note, children, initiallyOpen = true) {
  const label = [title, note].filter(Boolean).join(" · ");
  if (!children.length) return element("section", label);
  const details = element("details");
  details.open = folds.get(id) ?? initiallyOpen;
  details.addEventListener("toggle", () => folds.set(id, details.open));
  details.append(element("summary", label), ...children);
  return details;
}

function attention(need, now, quiet = false) {
  const node = quiet ? element("div", "", "card") : card(need.title, need.level);
  node.append(element("div", need.text));
  if (need.reason) node.append(element("div", need.reason, "muted"));
  const facts = element("div", [need.repository, said(need.time, now)].filter(Boolean).join(" · "), "muted");
  for (const {link, text} of need.links ?? []) {
    if (link.to !== "url" || !link.url?.startsWith("https://")) continue;
    const anchor = element("a", text);
    anchor.href = link.url;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    anchor.addEventListener("click", event => {
      event.preventDefault();
      send({id: nextId++, method: "ui/open-link", params: {url: link.url}});
    });
    facts.append(" ", anchor);
  }
  node.append(facts);
  return node;
}

function entry(row, now) {
  const node = card([row.pill?.text, row.title].filter(Boolean).join(" · "), row.pill?.tone);
  const facts = row.paneFacts.map(one => said(one, now)).filter(Boolean);
  node.append(element("div", facts.join(" · "), "muted"));
  return node;
}

function gate(gate, now) {
  const node = card(gate.title);
  const facts = (gate.facts ?? []).map(one => said(one, now)).filter(Boolean).join(" · ");
  if (!gate.bar) {
    node.append(element("div", facts, "muted"));
    return node;
  }
  const {from, low, high, lateAt, brief, usual, due} = gate.bar;
  const ran = Math.max(0, now - from);
  const late = now - lateAt > 30;
  if (late) node.dataset.tone = "warning";
  const elapsed = `${estimate(ran)} in`;
  const afterward = late ? `${estimate(now - lateAt)} over` : said(due, now);
  const top = element("div", "", "across");
  top.append(node.firstChild, element("strong", elapsed, "duration"));
  const bottom = element("div", "", "across muted");
  bottom.append(element("span", facts || brief), element("span", afterward, "duration"));
  const width = Math.max(high * 1.2, ran * 1.05, 60);
  const percent = seconds => Math.min(100, 100 * seconds / width);
  node.append(top, bar(percent(ran), percent(low), percent(high),
    [elapsed, usual, afterward].filter(Boolean).join(" · ")));
  if (usual) node.append(element("div", usual, "muted"));
  node.append(bottom);
  return node;
}

function render(data) {
  const now = data.at / 1000;
  const repos = data.repositories.map(one => [one.name, one.waiting || one.level === "active"
    ? `${one.name} · ${one.headline}` : one.name]);
  const options = [["all", "All repositories"], ...repos];
  const old = Array.from(scope.options);
  if (options.length !== old.length || options.some(([name, label], i) => old[i].value !== name || old[i].text !== label)) {
    const previousScope = scope.value;
    scope.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
    scope.value = options.some(([value]) => value === previousScope) ? previousScope : "all";
  }
  // Each thread has its own iframe. Keep its host-provided ID if a later bridge call omits it.
  hostChat = data.hostChat ?? hostChat;
  binding.hidden = Boolean(hostChat);
  if (connectRequested && data.chatBinding === "manual") {
    binding.open = false;
    connectRequested = false;
  }
  binding.querySelector("summary").textContent = data.chatBinding === "manual" ? "Change connected chat" : "Connect this chat";
  const content = [];
  if (data.verdict) {
    const verdict = data.verdict;
    const node = card(verdict.label ? `● ${verdict.label}` : verdict.heading, verdict.level);
    if (data.verdictReason) node.append(element("div", data.verdictReason));
    if (verdict.summary) node.append(element("div", said(verdict.summary, now), "muted"));
    else if (!data.verdictReason && verdict.text) node.append(element("div", verdict.text, "muted"));
    if (verdict.forecast?.bar) {
      const {from, to, late} = verdict.forecast.bar;
      const forecast = said(verdict.forecast.text, now);
      if (late) node.dataset.tone = "warning";
      node.append(bar(100 * (now - from) / Math.max(1, to - from), 0, 0, forecast), element("div", forecast, "muted"));
    }
    content.push(node);
  }
  content.push(...data.needs.map(need => attention(need, now)));
  if (data.notices.length) content.push(folded("notices", data.noticeLine, "", data.notices.map(need => attention(need, now, true)), false));
  if (data.chatBinding) {
    content.push(folded("mine", "This session", said(data.mineSummary, now), data.mine.map(row => entry(row, now))));
  }
  const round = [...data.notes.map(note => element("div", said(note, now), "muted")), ...data.gates.map(one => gate(one, now))];
  content.push(folded("round", "Current round", data.roundSummary, round));
  if (data.chatBinding && data.waiting.length) {
    const list = data.waiting.map(row => {
      const line = element("div", "", "waiting");
      const subject = element("span", `${row.linePlace}  ${row.title}`);
      subject.title = row.title;
      line.append(subject, element("span", row.yours ? "yours" : (row.tag?.repository ?? ""), row.yours ? "yours" : "muted"));
      return line;
    });
    if (data.waitingRemainder) list.push(element("div", data.waitingRemainder, "muted"));
    content.push(folded("waiting", "Waiting", data.waitingSummary, list));
  }
  queue.replaceChildren(...content);
  status.textContent = `Read at ${clock(new Date(data.at))} · every 10s`;
}

function schedule() {
  clearTimeout(timer);
  timer = setTimeout(() => refresh(), EVERY);
}

function refresh() {
  if (!connected || document.hidden) return;
  if (pending) { refreshAgain = true; return; }
  const id = nextId++;
  pending = {id, timeout: setTimeout(() => finish(id, null, "Queuekeeper did not answer."), EVERY)};
  const linkedChat = hostChat || chosenChat;
  send({id, method: "tools/call", params: {name: TOOL, arguments: {scope: scope.value, ...(linkedChat ? {chat: linkedChat} : {})}}});
}

function finish(id, data, error) {
  if (pending?.id !== id) return;
  clearTimeout(pending.timeout);
  pending = undefined;
  if (refreshAgain) {
    refreshAgain = false;
    refresh();
    return;
  }
  if (data) {
    reading = data;
    render(data);
  } else {
    status.textContent = reading ? `Not updated since ${clock(new Date(reading.at))}. ${error}` : error;
  }
  schedule();
}

window.addEventListener("message", ({source, data}) => {
  if (source !== window.parent || data?.jsonrpc !== "2.0") return;
  if (data.id === 1 && data.result) {
    connected = true;
    send({method: "ui/notifications/initialized"});
    // Let the host's initial tool result populate the pane, then poll through the bridge.
    schedule();
  } else if (data.method === "ui/notifications/tool-result" && data.params?.structuredContent && !reading && !pending) {
    reading = data.params.structuredContent;
    render(reading);
  } else if (data.id === pending?.id && pending) {
    const result = data.result;
    finish(data.id, result?.structuredContent, result?.content?.[0]?.text ?? data.error?.message ?? "The queue could not be read.");
  }
});
scope.addEventListener("change", () => {
  reading = undefined;
  queue.replaceChildren();
  status.textContent = "Reading the queue…";
  refresh();
});
document.querySelector("#connect").addEventListener("submit", event => {
  event.preventDefault();
  chosenChat = chat.value.trim();
  connectRequested = true;
  reading = undefined;
  queue.replaceChildren();
  refresh();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
  else clearTimeout(timer);
});
send({id: 1, method: "ui/initialize", params: {
  appInfo: {name: "Queuekeeper", version: "0.1.0"}, appCapabilities: {}, protocolVersion: "2026-01-26",
}});
