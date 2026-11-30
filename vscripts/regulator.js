// Thermostat / Hygrostat: CFG.q = t | h, CFG.f = Feld im Sensorstatus (tC / rh), CFG.sk = Sensor-Komponente,
// CFG.loc = Script läuft auf dem Sensor, CFG.mq = MQTT-Thema (leer = kein MQTT), CFG.hy = Hysterese,
// CFG.mc = Mindestlaufzeit/-pause in s, CFG.to = Zeitlimit ohne Messwert in s (0 = nie), CFG.fs = off | keep.
// Modi: heat / wet = Ausgang erhöht den Wert, cool / dry = Ausgang senkt ihn, off = Ausgang aus.
var VAL = null;   // letzter Messwert
var VT = 0;       // wann empfangen (Uptime s)
var VSRC = null;  // woher: http | mqtt | local | eval
var OUT = null;   // zuletzt geschalteter Ausgang
var OT = -100000; // wann geschaltet
var N = 0;
var T0 = now();  // Script-Start
var CT = null;   // geplanter Regel-Durchlauf (nie mehr als ein Timer)

function soon() {
  if (!CT) CT = Timer.set(10, false, function () { CT = null; control(); });
}

function feed(v, src) {
  v = Number(v);
  if (!(v === v)) return "nan";
  VAL = v;
  VT = now();
  VSRC = src || "eval";
  soon();
  return "ok";
}

function want() {
  if (!STLOADED || !ST.en) return null;
  if (ST.md === "off") return false;
  // Noch kein Messwert seit dem Start: erst nach Ablauf des Zeitlimits eingreifen (nicht sofort ausschalten)
  if (VAL === null && (!CFG.to || now() - T0 < CFG.to)) return null;
  if (VAL === null || (CFG.to && now() - VT > CFG.to)) return CFG.fs === "keep" ? OUT : false;
  var lo = ST.sp - CFG.hy;
  var hi = ST.sp + CFG.hy;
  if (ST.md === "heat" || ST.md === "wet") {
    if (VAL < lo) return true;
    if (VAL > hi) return false;
    return OUT === null ? VAL < ST.sp : OUT;
  }
  if (VAL > hi) return true;
  if (VAL < lo) return false;
  return OUT === null ? VAL > ST.sp : OUT;
}

function control() {
  var w = want();
  if (w === null || w === OUT) return;
  // Mindestlaufzeit/-pause – außer beim Ausschalten über Modus »Aus«
  if (OUT !== null && ST.md !== "off" && now() - OT < CFG.mc) return;
  OUT = w;
  OT = now();
  setAll(w);
}

function tick() {
  control();
  // Alle 10 Minuten den Ausgang erneut setzen (z. B. nach einem Neustart des Zielgeräts)
  N++;
  if (N >= 20 && OUT !== null && STLOADED && ST.en) { N = 0; setAll(OUT); }
}

function changed() {
  OUT = null;
  OT = -100000;
  soon();
}

function diag() {
  return JSON.stringify({ en: ST.en, md: ST.md, sp: ST.sp, v: VAL, age: VAL === null ? null : now() - VT, src: VSRC,
    out: OUT, up: now(), lastr: LASTR, lasta: LASTA });
}

if (CFG.loc) {
  Shelly.addStatusHandler(function (s) {
    if (s && s.component === CFG.sk && s.delta && typeof s.delta[CFG.f] === "number") feed(s.delta[CFG.f], "local");
  });
  var s0 = Shelly.getComponentStatus(CFG.sk);
  if (s0 && typeof s0[CFG.f] === "number") feed(s0[CFG.f], "local");
} else {
  // Webhook des Sensors: http://<dieses Gerät>/script/<id>/v?v=21.4
  HTTPServer.registerEndpoint("v", function (req, res) {
    var q = req.query || "";
    var parts = q.split("&");
    var r = "missing";
    for (var i = 0; i < parts.length; i++) {
      if (parts[i].slice(0, 2) === "v=") r = feed(parts[i].slice(2), "http");
    }
    res.code = r === "ok" ? 200 : 400;
    res.body = r;
    res.send();
  });
}

if (CFG.mq) {
  MQTT.subscribe(CFG.mq, function (topic, msg) {
    var o = JSON.parse(msg);
    if (!o || !o.params) return;
    var x = o.params[CFG.sk];
    if (x && typeof x[CFG.f] === "number") feed(x[CFG.f], "mqtt");
  });
}

load();
Timer.set(30000, true, tick);
