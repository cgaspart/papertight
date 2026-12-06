(() => {
  const root = document.querySelector("[data-gpu-live]");
  if (!root) return;
  const cards = {};
  root.querySelectorAll("[data-box]").forEach((el) => {
    cards[el.dataset.box] = {
      el,
      createdAt: el.dataset.createdAt ? Number(el.dataset.createdAt) : null,
      price: Number(el.dataset.price || 0),
    };
  });
  const names = Object.keys(cards);
  if (!names.length) return;

  const q = (c, sel) => c.el.querySelector(sel);
  const fmtBytes = (b) => {
    if (b == null) return "-";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (b >= 1024 && i < units.length - 1) { b /= 1024; i++; }
    return b.toFixed(i ? 1 : 0) + " " + units[i];
  };
  const since = (t) => {
    const s = Math.max(0, Date.now() / 1000 - t);
    const pad = (n) => String(Math.floor(n)).padStart(2, "0");
    return { text: Math.floor(s / 3600) + ":" + pad((s / 60) % 60) + ":" + pad(s % 60), hours: s / 3600 };
  };
  const setBar = (c, sel, frac) => {
    const fill = q(c, sel);
    if (!fill) return;
    const pct = frac == null ? 0 : Math.max(0, Math.min(100, frac * 100));
    fill.style.width = pct.toFixed(1) + "%";
  };

  const tick = () => {
    let total = 0;
    for (const c of Object.values(cards)) {
      if (!c.createdAt) continue;
      const t = since(c.createdAt);
      const cost = t.hours * c.price;
      total += cost;
      const clock = q(c, ".gpu-clock");
      const spent = q(c, ".gpu-cost");
      if (clock) clock.textContent = t.text;
      if (spent) spent.textContent = "$" + cost.toFixed(3);
    }
    const summarySpent = document.getElementById("gpu-live-spent");
    if (summarySpent) summarySpent.textContent = "$" + total.toFixed(3);
  };
  tick();
  setInterval(tick, 1000);

  const es = new EventSource("/gpu/stream");
  es.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    const c = cards[msg.box];
    if (!c) return;
    const d = msg.sample || {};
    const g = d.gpu || {};
    const cpu = d.cpu || {};
    const net = d.net || {};
    const stateEl = q(c, ".gpu-state");
    if (stateEl) {
      stateEl.textContent = d.engine ? "Ready" : "Loading";
      stateEl.className = "pill gpu-state " + (d.engine ? "live" : "warning");
    }
    const util = g.util == null ? "-" : g.util.toFixed(0) + "%";
    const temp = g.temp == null ? "-" : g.temp.toFixed(0) + "°C";
    const vram = (g.vram_used == null ? "-" : (g.vram_used / 1024).toFixed(1)) + " / " +
                 (g.vram_total == null ? "-" : (g.vram_total / 1024).toFixed(1)) + " GiB";
    const power = (g.power == null ? "-" : g.power.toFixed(0)) + " / " +
                  (g.power_limit == null ? "-" : g.power_limit.toFixed(0)) + " W";
    const cpuText = cpu.percent == null ? "-" : cpu.percent.toFixed(0) + "% (" + Number(cpu.cores || 0).toFixed(1) + "c)";
    const memText = d.mem ? (d.mem.used / 2 ** 30).toFixed(1) + " / " + (d.mem.limit / 2 ** 30).toFixed(1) + " GiB" : "-";
    const netText = "↓ " + (net.rx_rate == null ? "-" : fmtBytes(net.rx_rate) + "/s") +
                    " · ↑ " + (net.tx_rate == null ? "-" : fmtBytes(net.tx_rate) + "/s");
    if (q(c, ".gpu-util")) q(c, ".gpu-util").textContent = util;
    if (q(c, ".gpu-temp")) q(c, ".gpu-temp").textContent = temp;
    if (q(c, ".gpu-vram")) q(c, ".gpu-vram").textContent = vram;
    if (q(c, ".gpu-power")) q(c, ".gpu-power").textContent = power;
    if (q(c, ".gpu-cpu")) q(c, ".gpu-cpu").textContent = cpuText;
    if (q(c, ".gpu-mem")) q(c, ".gpu-mem").textContent = memText;
    if (q(c, ".gpu-net")) q(c, ".gpu-net").textContent = netText;
    setBar(c, ".gpu-util-fill", g.util == null ? null : g.util / 100);
    setBar(c, ".gpu-vram-fill", g.vram_used != null && g.vram_total ? g.vram_used / g.vram_total : null);
    setBar(c, ".gpu-power-fill", g.power != null && g.power_limit ? g.power / g.power_limit : null);
  };
  es.addEventListener("down", (ev) => {
    const msg = JSON.parse(ev.data);
    const c = cards[msg.box];
    if (!c) return;
    const stateEl = q(c, ".gpu-state");
    if (stateEl) {
      stateEl.textContent = msg.reason || "Down";
      stateEl.className = "pill gpu-state " + (msg.reason === "waiting for the instance to start" ? "warning" : "error");
    }
  });
  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) setTimeout(() => location.reload(), 5000);
  };
})();
