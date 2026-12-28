// Simulation des Fallback-Scripts mit Hue-Sensoren: node tests/sim_fallback_sensors.js
const fs = require("fs");
const path = require("path");
const root = path.join(__dirname, "..");
const cfg = {
  timeout: 180, grace: 15, ws: true, hue: "https://bridge/api/KEY/",
  b: [{ n: 0, t: "hb", i: [], dim: true, g: [{ k: "l", ch: 0 }], sc: [] },
      { n: 1, t: "hm", i: [], dim: true, g: [{ k: "y", ip: "1.2.3.4", ch: 0 }], sc: [] }],
  hs: [{ b: 0, id: "10", m: "b" }, { b: 1, id: "21", m: "l" }, { b: 1, id: "20", m: "m", off: 30, ll: "21" }],
};
const code = fs.readFileSync(path.join(root, "fallback_script.js"), "utf8").replace("__CFG__", JSON.stringify(cfg))
  + "\n" + fs.readFileSync(path.join(root, "fallback_sensors.js"), "utf8");

let clock = 1000000, uptime = 0, wsConnected = true, timers = [], tid = 0;
const sensors = { "10": { lastupdated: "t0", buttonevent: 1002 }, "20": { presence: false, lastupdated: "x" }, "21": { dark: true } };
const calls = [];
const Shelly = {
  getComponentStatus: (c) => (c === "sys" ? { unixtime: clock } : c === "ws" ? { connected: wsConnected } : {}),
  getUptimeMs: () => uptime,
  call: (m, p, cb) => {
    if (m === "HTTP.GET" && p.url.indexOf("/sensors/") > 0) {
      const id = p.url.split("/sensors/")[1];
      setImm(() => cb({ code: 200, body: JSON.stringify({ state: sensors[id] }) }));
      return;
    }
    if (m === "KVS.GetMany") { setImm(() => cb({ items: {} })); return; }
    calls.push([m, p.url || JSON.stringify(p)]);
    setImm(() => cb({ code: 200 }));
  },
  addEventHandler: () => {}, addStatusHandler: () => {},
};
const imm = [];
function setImm(f) { imm.push(f); }
const Timer = {
  set: (ms, rep, f) => { const t = { id: ++tid, at: uptime + ms, ms, rep, f }; timers.push(t); return t.id; },
  clear: (id) => { timers = timers.filter((t) => t.id !== id); },
};
new Function("Shelly", "Timer", code + "\n;globalThis.__dbg={get HSON(){return HSON}, get HSOFF(){return HSOFF}, take: function(){return hsTake()}};")(Shelly, Timer);
if (timers.length > 5) throw new Error("zu viele Timer: " + timers.length);

function run(ms) {
  const end = uptime + ms;
  while (true) {
    while (imm.length) imm.shift()();
    timers.sort((a, b) => a.at - b.at);
    const t = timers[0];
    if (!t || t.at > end) break;
    clock += (t.at - uptime) / 1000; uptime = t.at;
    if (t.rep) t.at += t.ms; else timers.shift();
    t.f();
  }
  clock += (end - uptime) / 1000; uptime = end;
}
let fails = 0;
function expect(desc, cond) { console.log((cond ? "ok   " : "FAIL ") + desc); if (!cond) fails++; }

run(5000);
expect("HA läuft: keine Abfragen, keine Aktionen", calls.length === 0);
wsConnected = false; run(20000);
expect("HA weg: nur Ausgangswerte, noch keine Aktion", calls.length === 0);
sensors["10"] = { lastupdated: "t1", buttonevent: 1002 }; run(3000);
expect("Taste 1 kurz → eigener Ausgang ein", calls.some((c) => c[0] === "Switch.Set" && c[1].includes('"on":true')));
calls.length = 0; run(3000);
expect("gleicher Stand → keine Wiederholung", calls.length === 0);
sensors["10"] = { lastupdated: "t2", buttonevent: 4000 }; run(3000);
expect("Taste 4 gedrückt → noch nichts", calls.length === 0);
sensors["10"] = { lastupdated: "t3", buttonevent: 4002 }; run(3000);
expect("Taste 4 losgelassen → aus", calls.some((c) => c[0] === "Switch.Set" && c[1].includes('"on":false')));
calls.length = 0;
sensors["20"] = { presence: true }; run(3000);
expect("Bewegung (dunkel) → Ziel-Shelly ein", calls.some((c) => c[1].includes("Set?id=0&on=true")));
calls.length = 0;
sensors["20"] = { presence: false }; run(20000);
expect("keine Bewegung: noch nicht aus (30 s)", calls.length === 0);
sensors["20"] = { presence: true }; run(3000); sensors["20"] = { presence: false }; run(20000);
expect("erneute Bewegung verlängert", calls.length === 0);
run(15000);
expect("nach 30 s ohne Bewegung → aus", calls.some((c) => c[1].includes("on=false")));
calls.length = 0;
sensors["21"] = { dark: false }; run(65000);
sensors["20"] = { presence: true }; run(3000);
expect("hell → Bewegung schaltet nicht", calls.length === 0);
sensors["20"] = { presence: false }; sensors["21"] = { dark: true }; run(65000);
sensors["20"] = { presence: true }; run(3000);
expect("wieder dunkel → schaltet", calls.some((c) => c[1].includes("on=true")));
calls.length = 0;
wsConnected = true; run(5000);
sensors["10"] = { lastupdated: "t9", buttonevent: 1002 }; run(3000);
expect("HA zurück: Taste wird ignoriert", !calls.some((c) => c[0] === "Switch.Set"));
run(65000);
expect("HA zurück: wartet auf die Übernahme, schaltet noch nicht aus", !calls.some((c) => c[1].includes("on=false")));
run(180000);
expect("ohne Übernahme: Licht geht nach Wartezeit + 60 s aus", calls.some((c) => c[1].includes("on=false")));
expect("ohne Übernahme: hsTake danach leer", globalThis.__dbg.take() === "");

// Zweiter Ausfall: diesmal übernimmt der Manager
calls.length = 0;
sensors["20"] = { presence: false };
wsConnected = false; run(20000);
sensors["20"] = { presence: true }; run(3000);
expect("2. Ausfall: Bewegung → ein", calls.some((c) => c[1].includes("on=true")));
expect("hsTake bei HA weg: leer", globalThis.__dbg.take() === "");
wsConnected = true; run(2000);
calls.length = 0;
const took = globalThis.__dbg.take();
expect("hsTake nach Rückkehr: Belegung 1 ohne Aus-Zeit", took === "[[1,-1]]");
expect("hsTake zweimal: leer", globalThis.__dbg.take() === "");
run(300000);
expect("nach Übernahme: Script schaltet nicht mehr aus", calls.length === 0);
process.exit(fails ? 1 : 0);
