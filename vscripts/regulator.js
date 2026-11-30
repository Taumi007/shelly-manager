// Thermostat / Hygrostat: CFG.f = Feld im Sensorstatus (tC / rh), CFG.sk = Sensor-Komponente,
// CFG.loc = Script läuft auf dem Sensor, CFG.mq = MQTT-Thema (leer = kein MQTT), CFG.hy = Hysterese,
// CFG.mc = Mindestlaufzeit/-pause in s, CFG.to = Zeitlimit ohne Messwert in s (0 = nie), CFG.fs = off | keep.
// Zwei Ausgangsgruppen: CFG.t (Gruppe 0) und CFG.t2 (Gruppe 1). CFG.mm = Richtung je Modus und Gruppe:
// "u" = Ausgang erhöht den Wert (Heizen, Befeuchten), "d" = senkt ihn (Kühlen, Entfeuchten), "" = aus.
// Sind beide Gruppen aktiv (Automatisch), regelt jede nur auf ihrer Seite des Sollwerts – nie beide zugleich.
var GR = [CFG.t, CFG.t2 || []];
var VAL = null;   // letzter Messwert
var VT = 0;       // wann empfangen (Uptime s)
var VSRC = null;  // woher: http | mqtt | local | ha | eval
var OUT = [null, null];          // zuletzt geschaltet je Gruppe
var OT = [-100000, -100000];     // wann geschaltet je Gruppe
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

// Soll Gruppe g an sein? null = nichts tun
function want(g) {
  if (!STLOADED || !ST.en) return null;
  var dirs = CFG.mm[ST.md];
  if (!dirs || !dirs[g]) return false;   // »Aus« oder Gruppe in diesem Modus nicht beteiligt
  // Noch kein Messwert seit dem Start: erst nach Ablauf des Zeitlimits eingreifen (nicht sofort ausschalten)
  if (VAL === null && (!CFG.to || now() - T0 < CFG.to)) return null;
  if (VAL === null || (CFG.to && now() - VT > CFG.to)) return CFG.fs === "keep" ? OUT[g] : false;
  var cur = OUT[g];
  var both = dirs[0] && dirs[1];
  var lo = ST.sp - CFG.hy;
  var hi = ST.sp + CFG.hy;
  if (dirs[g] === "u") {
    if (both) hi = ST.sp;               // Automatisch: nur unterhalb des Sollwerts
    if (VAL < lo) return true;
    if (VAL > hi) return false;
    return cur === null ? (!both && VAL < ST.sp) : cur;
  }
  if (both) lo = ST.sp;                 // Automatisch: nur oberhalb des Sollwerts
  if (VAL > hi) return true;
  if (VAL < lo) return false;
  return cur === null ? (!both && VAL > ST.sp) : cur;
}

function control() {
  for (var g = 0; g < 2; g++) {
    if (!GR[g].length) continue;
    var w = want(g);
    if (w === null || w === OUT[g]) continue;
    // Mindestlaufzeit/-pause – außer beim Ausschalten, weil der Modus die Gruppe nicht (mehr) braucht
    var dirs = CFG.mm[ST.md];
    var forced = !w && (!dirs || !dirs[g]);
    if (!forced && OUT[g] !== null && now() - OT[g] < CFG.mc) continue;
    // Nie beide Gruppen zugleich einschalten
    if (w && OUT[1 - g] === true) continue;
    OUT[g] = w;
    OT[g] = now();
    setList(GR[g], w);
  }
}

function tick() {
  control();
  // Alle 10 Minuten die Ausgänge erneut setzen (z. B. nach einem Neustart des Zielgeräts)
  N++;
  if (N >= 20 && STLOADED && ST.en) {
    N = 0;
    for (var g = 0; g < 2; g++) if (OUT[g] !== null && GR[g].length) setList(GR[g], OUT[g]);
  }
}

function changed() {
  OUT = [null, null];
  OT = [-100000, -100000];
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
