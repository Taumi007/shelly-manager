// Simulation der Shelly-Script-API für vscripts/*.js – Aufruf: node tests/sim_vscripts.js
const fs = require("fs");
const path = require("path");
const assert = require("assert");
const dir = path.join(__dirname, "..", "vscripts");

function run(template, cfg, kvs, status) {
  let up = 0;
  const timers = [];
  const calls = [];
  const handlers = { status: [], endpoints: {} };
  const api = {
    Shelly: {
      getUptimeMs: () => up,
      getComponentStatus: (k) => status[k],
      call: (m, p, cb) => { calls.push([m, p]); if (m === "KVS.Get") cb({ value: kvs }); else cb({}, 0, ""); },
      addStatusHandler: (fn) => handlers.status.push(fn),
    },
    Timer: {
      set: (ms, rep, fn) => { const t = { at: up + ms, ms, rep, fn }; timers.push(t); return t; },
      clear: (t) => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); },
    },
    HTTPServer: { registerEndpoint: (n, fn) => { handlers.endpoints[n] = fn; } },
    MQTT: { subscribe: () => {} },
  };
  const code = fs.readFileSync(path.join(dir, "_common.js"), "utf8").replace("__CFG__", JSON.stringify(cfg)).replace(/__\w+__/g, "x")
    + fs.readFileSync(path.join(dir, template + ".js"), "utf8")
    + "\n;return {feed: typeof feed==='function'?feed:null, diag: diag, load: load};";
  const fns = new Function("Shelly", "Timer", "HTTPServer", "MQTT", code)(api.Shelly, api.Timer, api.HTTPServer, api.MQTT);
  function advance(ms) {
    const end = up + ms;
    for (;;) {
      timers.sort((a, b) => a.at - b.at);
      const t = timers[0];
      if (!t || t.at > end) break;
      up = t.at;
      if (t.rep) t.at += t.ms; else timers.shift();
      t.fn();
    }
    up = end;
  }
  const sets = () => calls.filter((c) => c[0] !== "KVS.Get").map((c) => c[1].url || `${c[0]} ${c[1].id} ${c[1].on}`);
  return { advance, calls, sets, status, fns, handlers };
}

// Master/Slave: über 5 W nach 1 s ein, unter 4 W nach 15 s aus
{
  const st = { "switch:0": { output: true, apower: 0 } };
  const s = run("master_slave", { m: "switch:0", on: 5, off: 4, don: 1, doff: 15, mo: true,
    t: [{ ip: "10.0.0.11", c: "switch", id: 0 }, { ip: "", c: "switch", id: 1 }] }, '{"en":true}', st);
  s.advance(20000);
  assert.deepStrictEqual(s.sets(), ["http://10.0.0.11/rpc/Switch.Set?id=0&on=false", "Switch.Set 1 false"], "Start: aus");
  s.calls.length = 0;
  st["switch:0"].apower = 80;
  s.advance(500);
  assert.deepStrictEqual(s.sets(), [], "noch nicht nach 0,5 s");
  s.advance(3000);
  assert.deepStrictEqual(s.sets(), ["http://10.0.0.11/rpc/Switch.Set?id=0&on=true", "Switch.Set 1 true"], "ein");
  s.calls.length = 0;
  st["switch:0"].apower = 4.5;   // im Hysterese-Band: nichts
  s.advance(60000);
  assert.deepStrictEqual(s.sets(), []);
  st["switch:0"].apower = 1;
  s.advance(10000);
  assert.deepStrictEqual(s.sets(), [], "noch keine 15 s");
  st["switch:0"].apower = 50; s.advance(2000); st["switch:0"].apower = 1;  // kurzer Ausschlag setzt Wartezeit zurück
  s.advance(14000);
  assert.deepStrictEqual(s.sets(), [], "Wartezeit neu");
  s.advance(3000);
  assert.deepStrictEqual(s.sets(), ["http://10.0.0.11/rpc/Switch.Set?id=0&on=false", "Switch.Set 1 false"], "aus");
  console.log("ok master_slave");
}

// Lichtgruppe: nur aus, nur vom Wandschalter
{
  const st = { "switch:0": { output: true, source: "button" } };
  const s = run("light_group", { l: "switch:0", md: "off", src: ["button", "switch", "input"], t: [{ ip: "10.0.0.12", c: "light", id: 0 }] }, '{"en":true}', st);
  s.advance(100);
  const ev = (on, src) => { st["switch:0"].source = src; s.handlers.status.forEach((f) => f({ component: "switch:0", delta: { output: on } })); s.advance(100); };
  ev(true, "button");
  ev(false, "WS_in");
  assert.deepStrictEqual(s.sets(), [], "ein und HA-aus ignoriert");
  ev(false, "button");
  assert.deepStrictEqual(s.sets(), ["http://10.0.0.12/rpc/Light.Set?id=0&on=false"]);
  console.log("ok light_group");
}

// Thermostat: Heizen auf 21 ±0,3, Mindestpause 60 s, ohne Messwert nach 240 min aus
{
  const st = {};
  const s = run("regulator", { q: "t", f: "tC", sk: "temperature:0", loc: false, hy: 0.3, mc: 60, to: 14400, fs: "off", mq: "",
    t: [{ ip: "", c: "switch", id: 0 }], t2: [], mm: { heat: ["u", ""], cool: ["d", ""] } }, '{"en":true,"md":"heat","sp":21}', st);
  s.advance(100);
  const res = { send() {} };
  s.handlers.endpoints.v({ query: "v=20.5" }, res);
  s.advance(100);
  assert.strictEqual(res.code, 200);
  assert.deepStrictEqual(s.sets(), ["Switch.Set 0 true"], "zu kalt → ein");
  s.calls.length = 0;
  s.fns.feed(21.2, "http"); s.advance(100);
  assert.deepStrictEqual(s.sets(), [], "im Band bleibt ein");
  s.fns.feed(21.5, "http"); s.advance(100);
  assert.deepStrictEqual(s.sets(), [], "Mindestlaufzeit");
  s.advance(60000);
  assert.deepStrictEqual(s.sets(), ["Switch.Set 0 false"], "nach Mindestlaufzeit aus");
  s.calls.length = 0;
  s.fns.feed(20, "http"); s.advance(31000);
  assert.deepStrictEqual(s.sets(), [], "Mindestpause");
  s.advance(31000);
  assert.deepStrictEqual(s.sets(), ["Switch.Set 0 true"]);
  s.calls.length = 0;
  s.advance(14400 * 1000 + 60000);
  assert.ok(s.sets().includes("Switch.Set 0 false"), "Zeitlimit ohne Messwert → aus");
  assert.deepStrictEqual(JSON.parse(s.fns.diag()).out, [false, null]);
  console.log("ok regulator");
}

// Hygrostat »Beides«: Gruppe 0 entfeuchtet über 63 %, Gruppe 1 befeuchtet unter 57 %, nie beide zugleich
{
  const s = run("regulator", { f: "rh", sk: "humidity:0", loc: false, hy: 3, mc: 0, to: 0, fs: "off", mq: "",
    t: [{ ip: "10.0.0.2", c: "switch", id: 0 }], t2: [{ ip: "", c: "switch", id: 0 }],
    mm: { auto: ["d", "u"], dry: ["d", ""], wet: ["", "u"] } }, '{"en":true,"md":"auto","sp":60}', {});
  s.advance(100);
  const step = (v) => { s.calls.length = 0; s.fns.feed(v); s.advance(100); return s.sets(); };
  assert.deepStrictEqual(step(60), ["http://10.0.0.2/rpc/Switch.Set?id=0&on=false", "Switch.Set 0 false"], "am Sollwert: definiert beide aus");
  assert.deepStrictEqual(step(64), ["http://10.0.0.2/rpc/Switch.Set?id=0&on=true"], "zu feucht → entfeuchten");
  assert.deepStrictEqual(step(61), [], "über dem Sollwert weiter entfeuchten");
  assert.deepStrictEqual(step(59.5), ["http://10.0.0.2/rpc/Switch.Set?id=0&on=false"], "unter dem Sollwert → Entfeuchter aus");
  assert.deepStrictEqual(step(58), [], "Totzone");
  assert.deepStrictEqual(step(56), ["Switch.Set 0 true"], "zu trocken → befeuchten");
  assert.deepStrictEqual(step(60.5), ["Switch.Set 0 false"], "über dem Sollwert → Befeuchter aus");
  console.log("ok hygrostat auto");
}
