// Shelly Manager – virtuelles Gerät »__NAME__« (__TYPE__). Vom Shelly Manager erzeugt,
// Änderungen hier werden beim nächsten Abgleich überschrieben.
// Zustand (an/aus, Modus, Sollwert) steht im KVS »__KVS__« und wird vom Manager per Script.Eval »load()« neu gelesen.
var CFG = __CFG__;
var ST = { en: true };
var STLOADED = false;
// Diagnose, abrufbar per Script.Eval »diag()«
var LASTR = null;
var LASTA = null;

// Sekunden seit dem Start – unabhängig davon, ob die Uhrzeit schon synchronisiert ist
function now() {
  return Math.floor(Shelly.getUptimeMs() / 1000);
}

// Aufrufe nacheinander (Shelly erlaubt nur wenige gleichzeitige Aufrufe). Flach gehalten wegen des kleinen
// Script-Stacks: Senden immer in einem eigenen Timer-Durchlauf, keine Array.shift/indexOf.
var queue = [];
var qh = 0;
var busy = false;
var pumpT = null;
function kick() {
  if (!busy && !pumpT && qh < queue.length) pumpT = Timer.set(10, false, pump);
}
function pump() {
  pumpT = null;
  if (busy || qh >= queue.length) return;
  busy = true;
  var c = queue[qh];
  qh++;
  if (qh >= queue.length) { queue = []; qh = 0; }
  Shelly.call(c[0], c[1], function (r, e, m) {
    LASTR = [c[0], c[1].url || c[1].id, e, m, now()];
    busy = false;
    kick();
  });
}

// Ziel {ip, c, id}: leere IP = eigener Ausgang, sonst per HTTP an den anderen Shelly
function setOut(t, on) {
  var m = t.c === "light" ? "Light" : "Switch";
  if (t.ip === "") queue.push([m + ".Set", { id: t.id, on: on }]);
  else queue.push(["HTTP.GET", { url: "http://" + t.ip + "/rpc/" + m + ".Set?id=" + t.id + "&on=" + (on ? "true" : "false"), timeout: 5 }]);
}
function setList(list, on) {
  LASTA = [on, now()];
  for (var i = 0; i < list.length; i++) setOut(list[i], on);
  kick();
}
function setAll(on) {
  setList(CFG.t, on);
}

function load() {
  Shelly.call("KVS.Get", { key: "__KVS__" }, function (r) {
    if (r && r.value) {
      var s = JSON.parse(r.value);
      if (s) ST = s;
    }
    STLOADED = true;
    if (typeof changed === "function") changed();
  });
  return "ok";
}
