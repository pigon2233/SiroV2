// Kiosk background workstation HUD. Read-only: it polls /v1/brain/workstation and draws.
// Nothing here talks to SIRO's models. F9 shows or hides it.
(() => {
  "use strict";
  const POLL_MS = 3000;
  const LOG_LINES = 60; // oldest lines are dropped, so the DOM stays bounded
  const STORE = "siro.workstation.hidden";
  const nameOf = (source) => {
    if (source === "main") return "主腦";
    const match = /^worker(\d*)$/.exec(source || "");
    return match ? `背景${match[1] || "1"}` : source;
  };
  const order = (a, b) => (a === "main" ? -1 : b === "main" ? 1 : a.localeCompare(b, "en", { numeric: true }));
  const STATE = { idle: "待命", working: "運作中" };

  const svgNS = "http://www.w3.org/2000/svg";
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const svg = (tag, attrs) => {
    const node = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  };
  const clockOf = (seconds) => {
    const d = new Date(seconds * 1000);
    return d.toTimeString().slice(0, 8);
  };
  const span = (seconds) => {
    seconds = Math.max(0, Math.round(seconds));
    if (seconds < 60) return `${seconds}s`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, "0")}s`;
    const h = Math.floor(seconds / 3600);
    return h < 48 ? `${h}h${String(Math.floor((seconds % 3600) / 60)).padStart(2, "0")}m` : `${Math.floor(h / 24)}d`;
  };

  // ---- skeleton ----
  const root = el("div");
  root.id = "workstation";
  root.setAttribute("aria-hidden", "true");
  root.append(el("div", "ws-grid"));

  const reactor = el("div", "ws-reactor");
  const ring = (cls, r, width, dash, hot) => {
    const s = svg("svg", { viewBox: "0 0 200 200", class: cls });
    s.append(svg("circle", { cx: 100, cy: 100, r, "stroke-width": width, "stroke-dasharray": dash, class: hot ? "ws-hot" : "" }));
    return s;
  };
  reactor.append(
    ring("ws-ring-a", 96, 0.6, "2 6", false),
    ring("ws-ring-b", 88, 1.4, "60 18 6 18", true),
    ring("ws-ring-c", 78, 0.4, "1 3", false),
  );
  root.append(reactor);

  const left = el("section", "ws-panel ws-left");
  const right = el("section", "ws-panel ws-right");
  root.append(left, right);

  const box = (parent, title, grow) => {
    const node = el("div", grow ? "ws-box ws-grow" : "ws-box");
    const head = el("div", "ws-title");
    const label = el("span", "", title);
    const note = el("small");
    head.append(label, note);
    const body = el("div");
    node.append(head, body);
    parent.append(node);
    return { body, note };
  };

  const mood = box(left, "狀態總覽");
  const doing = el("div", "ws-doing", "讀取中…");
  const overview = el("div", "ws-mood-why", "");
  mood.body.append(doing, overview);
  const bars = []; // the four invented state numbers are gone; only real data is shown
  const why = el("div", "ws-mood-why");
  mood.body.append(why);

  const brains = box(left, "S.I.R.O // CORES");
  const ops = box(left, "ACTIVE OPERATIONS");
  // each box is only redrawn when what it shows has changed
  const log = box(left, "EVENT STREAM", true);

  const sys = box(right, "SYSTEM");
  const clock = el("div", "ws-clock", "--:--:--");
  const gauges = el("div", "ws-gauges");
  const gauge = (label) => {
    const wrap = el("div", "ws-gauge");
    const s = svg("svg", { viewBox: "0 0 100 100" });
    const length = 2 * Math.PI * 40;
    const fill = svg("circle", {
      cx: 50, cy: 50, r: 40, "stroke-width": 6, fill: "none", class: "ws-fill",
      "stroke-dasharray": `${length} ${length}`, "stroke-dashoffset": length,
      transform: "rotate(-90 50 50)",
    });
    s.append(
      svg("circle", { cx: 50, cy: 50, r: 40, "stroke-width": 6, fill: "none", class: "ws-track" }),
      fill,
    );
    const text = svg("text", { x: 50, y: 57, "text-anchor": "middle" });
    text.textContent = "--";
    s.append(text);
    wrap.append(s, el("div", "ws-gauge-label", label));
    gauges.append(wrap);
    return (percent) => {
      const value = Math.max(0, Math.min(100, Number(percent) || 0));
      fill.style.strokeDashoffset = String(length * (1 - value / 100));
      text.textContent = `${Math.round(value)}%`;
      wrap.classList.toggle("ws-high", value >= 80);
    };
  };
  const cpuGauge = gauge("CPU");
  const memGauge = gauge("MEMORY");
  const stats = el("dl", "ws-stats");
  sys.body.append(clock, gauges, stats);
  const procs = box(right, "PROCESS TREE", true);

  // ---- rendering ----
  const seenLog = [];
  let cursor = 0;

  const renderBrains = (data) => {
    brains.body.replaceChildren();
    const all = data.brains || {};
    for (const source of Object.keys(all).sort(order)) {
      const name = nameOf(source);
      const b = all[source];
      const on = b.state !== "idle";
      const row = el("div", on ? "ws-brain ws-on" : "ws-brain");
      row.append(
        el("span", "ws-dot"),
        el("span", "ws-brain-name", `${name} · ${STATE[b.state] || b.state}`),
        el("span", "ws-brain-time", span(b.elapsed)),
      );
      let label = on ? b.label : "";
      if (label) row.append(el("span", "ws-brain-label", label));
      brains.body.append(row);
    }
  };

  const renderOps = (data) => {
    const active = data.active || [];
    const workersBusy = Object.entries(data.brains || {}).filter(([k, b]) => k !== "main" && b.state !== "idle").length;
    const waiting = Math.max(0, (data.queue || 0) - workersBusy);
    ops.note.textContent = [active.length ? `${active.length} RUNNING` : "", waiting ? `${waiting} QUEUED` : ""].filter(Boolean).join(" · ");
    ops.body.replaceChildren();
    if (!active.length) {
      ops.body.append(el("div", "ws-empty", "— 沒有正在執行的指令 —"));
      return;
    }
    for (const op of active.slice(0, 5)) {
      const node = el("div", "ws-op");
      const head = el("div", "ws-op-head");
      head.append(el("span", "", `${nameOf(op.source)} ▸ ${op.tool}`), el("span", "", span(op.elapsed)));
      node.append(head, el("div", "ws-op-detail", op.detail || ""), el("div", "ws-op-bar"));
      ops.body.append(node);
    }
  };

  const renderLog = (data) => {
    const fresh = new Set();
    for (const event of data.events || []) {
      seenLog.push(event);
      fresh.add(event.seq);
    }
    while (seenLog.length > LOG_LINES) seenLog.shift();
    if (!fresh.size && log.body.childElementCount) return;
    log.body.replaceChildren();
    for (const event of seenLog.slice().reverse()) {
      const kind = event.kind === "tool" ? "ws-tool" : event.kind === "error" ? "ws-error" : event.kind === "done" ? "ws-done" : "";
      const line = el("div", `ws-log-line ${kind}${fresh.has(event.seq) ? " ws-new" : ""}`);
      const text = event.detail ? `${event.title} ${event.detail}` : (STATE[event.title] || event.title);
      line.append(
        el("span", "ws-log-time", clockOf(event.at)),
        el("span", "ws-log-src", nameOf(event.source)),
        el("span", "", text),
      );
      log.body.append(line);
    }
  };

  const renderSystem = (data) => {
    const s = data.system || {};
    cpuGauge(s.cpu);
    memGauge(s.memory);
    stats.replaceChildren();
    const rows = [
      ["LOAD", (s.load || []).join(" ")],
      ["MEM", s.memory_total_gb ? `${s.memory_used_gb} / ${s.memory_total_gb} GB` : "--"],
      ["CORES", s.cores ?? "--"],
      ["UPTIME", s.uptime ? span(s.uptime) : "--"],
    ];
    for (const [k, v] of rows) stats.append(el("dt", "", k), el("dd", "", String(v)));
  };

  const renderProcs = (data) => {
    const rows = data.processes || [];
    procs.note.textContent = `${rows.length} PROC`;
    procs.body.replaceChildren();
    if (!rows.length) {
      procs.body.append(el("div", "ws-empty", "— 大腦目前沒有啟動程序 —"));
      return;
    }
    for (const p of rows.slice(0, 16)) {
      const cls = ["ws-proc", p.depth === 0 ? "ws-root" : "", p.role === "worker" ? "ws-worker" : ""].join(" ");
      const line = el("div", cls);
      const cpu = el("span", p.cpu >= 20 ? "ws-proc-hot" : "", `${p.cpu}%`);
      line.append(
        el("span", "ws-proc-pid", String(p.pid)),
        cpu,
        el("span", "", `${"  ".repeat(p.depth)}${p.depth ? "└ " : ""}${p.command}`),
      );
      line.title = `${p.memory_mb} MB · ${span(p.elapsed)}`;
      procs.body.append(line);
    }
  };

  const drawn = {};
  const changed = (key, value) => {
    const next = JSON.stringify(value) || "";
    if (drawn[key] === next) return false;
    drawn[key] = next;
    return true;
  };

  const render = (data) => {
    const busy = Object.values(data.brains || {}).some((b) => b.state !== "idle");
    root.classList.toggle("ws-busy", busy);
    changed("brains", data.brains) && renderBrains(data);
    changed("ops", [data.active, data.queue]) && renderOps(data);
    renderLog(data);
    renderSystem(data);
    changed("procs", data.processes) && renderProcs(data);
  };

  // ---- state signal (written every 15s by the siro-state service) ----
  const research = document.createElement("div");
  const showResearch = (info) => {
    if (!research.isConnected) { research.className = why.className; doing.after(research); }
    if (!info) { research.textContent = ""; return; }
    const now = info.active ? `在查：${info.topic}` : "沒在查東西";
    research.textContent = info.last ? `${now}｜最近查到（${info.last.at}）：${info.last.text}` : now;
  };
  const quotaLine = document.createElement("div");
  const showQuota = (q) => {
    if (!quotaLine.isConnected) { quotaLine.className = why.className; research.after(quotaLine); }
    if (!q || !q.per_slot) { quotaLine.textContent = ""; return; }
    const slots = Object.entries(q.per_slot).map(([name, n]) => `${name}${n}/${q.per_slot_max}`).join(" ");
    quotaLine.textContent = `今天自由時間 ${q.total}/${q.total_max}（${slots}）${q.night ? "｜夜間不跑" : ""}`;
  };
  const pollMood = async () => {
    if (document.hidden || root.hidden) return;
    try {
      const response = await fetch("/vrm/siro-state.json", { cache: "no-store" });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      const stale = Date.now() / 1000 - data.t > 90;
      doing.textContent = stale ? "狀態服務沒有在更新（下面是舊數值）" : `正在做：${data.reason.replaceAll("他", "你")}`;
      showResearch(stale ? null : data.research);
      showQuota(stale ? null : data.quota);
      for (const draw of bars) draw(data.values);
      why.textContent = data.change ? `最近的改變 ${data.change.at}：${data.change.text.replaceAll("他", "你")}` : "";
    } catch {
      doing.textContent = "讀不到狀態";
    }
  };
  setInterval(pollMood, 15000);
  const hhmm = (iso) => new Date(iso).toTimeString().slice(0, 5);
  const pollStatus = async () => {
    if (document.hidden || root.hidden) return;
    try {
      const response = await fetch("/v1/brain/status", { cache: "no-store" });
      if (!response.ok) throw new Error(String(response.status));
      const d = await response.json();
      let usage = "用量可用";
      if (d.cooldown_until) {
        const mins = Math.max(0, Math.round((new Date(d.cooldown_until) - Date.now()) / 60000));
        usage = `用量冷卻到 ${hhmm(d.cooldown_until)}（還 ${mins} 分）`;
      } else if (!d.available) usage = "主腦目前不可用";
      const tasks = (d.tasks || []).length;
      const text = `主腦${d.busy ? "忙" : "閒"}｜${usage}｜路由 ${d.chat_route || "?"}｜${d.model || ""}｜背景任務 ${tasks}`;
      if (changed("overview", text)) overview.textContent = text;
    } catch {
      overview.textContent = "讀不到主腦狀態";
    }
  };
  setInterval(pollStatus, 10000);

  // Companion core (collapsed by default; only fetched while open).
  const comp = el("details", "ws-box ws-comp");
  comp.append(el("summary", "ws-title", "陪伴核心（點開看）"));
  const compBody = el("div", "ws-mood-why");
  comp.append(compBody);
  right.append(comp);
  const pollComp = async () => {
    if (!comp.open || document.hidden || root.hidden) return;
    try {
      const response = await fetch("/v1/brain/companion", { cache: "no-store" });
      if (!response.ok) throw new Error(String(response.status));
      const d = await response.json();
      const on = Object.entries(d.flags || {}).map(([k, v]) => `${v ? "●" : "○"}${k}`).join(" ");
      const lim = d.limits || {};
      const rows = (d.telemetry || []).slice(-5).reverse().map((r) =>
        `${String(r.spoken_at || r.at || "").slice(11, 16)} ${r.trigger_source || ""} → ${r.outcome || ""}`);
      compBody.textContent = [
        on,
        lim.daily_call_limit ? `每日呼叫上限 ${lim.daily_call_limit}｜安靜時段 ${lim.quiet}` : "",
        rows.length ? "主動開口：" + rows.join("；") : "還沒有主動開口紀錄",
      ].filter(Boolean).join("\n");
      compBody.style.whiteSpace = "pre-line";
    } catch {
      compBody.textContent = "讀不到陪伴核心狀態";
    }
  };
  comp.addEventListener("toggle", pollComp);
  setInterval(pollComp, 30000);


  // ---- loop ----
  let timer = 0;
  let failures = 0;
  const poll = async () => {
    timer = 0;
    if (document.hidden || root.hidden) return;
    try {
      const response = await fetch(`/v1/brain/workstation?after=${cursor}`, { cache: "no-store" });
      if (response.status === 403 || response.status === 404) {
        root.remove(); // not available on this host: no dashboard at all
        return;
      }
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      if (typeof data.seq === "number") {
        if (data.seq < cursor) seenLog.length = 0; // gateway restarted
        cursor = data.seq;
      }
      render(data);
      failures = 0;
    } catch {
      failures += 1;
    }
    schedule();
  };
  const schedule = () => {
    if (!timer) timer = setTimeout(poll, failures ? Math.min(15000, POLL_MS * 2 ** failures) : POLL_MS);
  };

  setInterval(() => {
    clock.textContent = new Date().toTimeString().slice(0, 8);
  }, 1000);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) schedule();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "F9") return;
    root.hidden = !root.hidden;
    localStorage.setItem(STORE, root.hidden ? "1" : "0");
    if (!root.hidden) schedule();
  });

  // The chat panel covers the right side; while it is open both columns sit on the left.
  const chat = document.querySelector("#pet-chat");
  const followChat = () => root.classList.toggle("ws-chat-open", Boolean(chat && !chat.hidden));
  if (chat) new MutationObserver(followChat).observe(chat, { attributes: true, attributeFilter: ["hidden"] });
  followChat();

  root.hidden = localStorage.getItem(STORE) === "1";
  document.body.prepend(root);
  schedule();
  pollMood();
  pollStatus();
})();
