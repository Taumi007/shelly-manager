// Master/Slave: CFG.m = Master-Komponente (»switch:0« / »pm1:0«), CFG.on/off = Schwellen in W,
// CFG.don/doff = Verzögerungen in s, CFG.mo = Slaves sofort aus, wenn der Master-Ausgang ausgeht.
var LV = null;     // zuletzt geschalteter Zustand der Slaves (null = noch nie)
var HI = 0;        // seit wann über der Einschaltschwelle
var LO = 0;        // seit wann unter der Ausschaltschwelle
var P = null;

function tick() {
  if (!STLOADED || !ST.en) return;
  var s = Shelly.getComponentStatus(CFG.m);
  if (!s) return;
  var t = now();
  if (CFG.mo && s.output === false) {
    HI = 0;
    if (LV !== false) { LV = false; setAll(false); }
    return;
  }
  var p = typeof s.apower === "number" ? s.apower : null;
  P = p;
  if (p === null) return;
  if (p >= CFG.on) {
    LO = 0;
    if (!HI) HI = t;
    if (LV !== true && t - HI >= CFG.don) { LV = true; setAll(true); }
  } else if (p < CFG.off) {
    HI = 0;
    if (!LO) LO = t;
    if (LV !== false && t - LO >= CFG.doff) { LV = false; setAll(false); }
  } else {
    HI = 0;
    LO = 0;
  }
}

// Automatik wieder an: beim nächsten Takt den passenden Zustand neu setzen
function changed() {
  LV = null;
  HI = 0;
  LO = 0;
}

function diag() {
  return JSON.stringify({ en: ST.en, p: P, lv: LV, hi: HI, lo: LO, up: now(), lastr: LASTR, lasta: LASTA });
}

load();
Timer.set(1000, true, tick);
