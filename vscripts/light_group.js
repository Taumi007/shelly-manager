// Lichtgruppe: CFG.l = Leitkanal (»switch:0« / »light:0«), CFG.md = sync | off | on,
// CFG.src = erlaubte Bedienquellen (leer = jede Änderung, sonst z. B. nur Wandschalter/Taster).
var LASTSRC = null;

Shelly.addStatusHandler(function (s) {
  if (!s || s.component !== CFG.l || !s.delta || typeof s.delta.output !== "boolean") return;
  if (!STLOADED || !ST.en) return;
  var on = s.delta.output;
  if (CFG.md === "off" && on) return;
  if (CFG.md === "on" && !on) return;
  var src = s.delta.source;
  if (!src) {
    var cur = Shelly.getComponentStatus(CFG.l);
    src = cur ? cur.source : null;
  }
  LASTSRC = src;
  if (CFG.src.length) {
    var ok = false;
    for (var i = 0; i < CFG.src.length; i++) if (CFG.src[i] === src) ok = true;
    if (!ok) return;
  }
  setAll(on);
});

function changed() {}

function diag() {
  return JSON.stringify({ en: ST.en, src: LASTSRC, up: now(), lastr: LASTR, lasta: LASTA });
}

load();
