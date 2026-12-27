// ── Hue-Sensoren ─────────────────────────────────────────────────────────────
// Nur bei ausgefallenem HA: der Shelly fragt die Sensoren reihum bei der Bridge ab (v1-API) und
// löst die Belegung aus. Läuft HA, wird nichts abgefragt. CFG.hs: [{b, id, m, off, ll}],
// m: b = Dimmschalter, m = Bewegungsmelder, l = Helligkeitssensor (für »nur bei Dunkelheit«).
// Ein einziger Timer für alles (Shelly erlaubt nur 5 je Script): Abfrage, Aus-Verzögerung, KVS.
var HS = CFG.hs;
var HSI = 0;          // nächster Sensor
var HSB = false;      // Abfrage unterwegs
var HSL = {};         // letzter Stand je Sensor (lastupdated bzw. presence); leer = noch kein Ausgangswert
var HSP = {};         // Dimmschalter: Taste, deren Drücken schon gewertet wurde
var HSD = {};         // Helligkeitssensor → dunkel?
var HSLT = {};        // Helligkeitssensor → letzte Abfrage
var HSON = {};        // Belegung vom Bewegungsmelder eingeschaltet
var HSOFF = {};       // Belegung → Zeitpunkt fürs Ausschalten (0 = keiner)
var HSTK = 0;
var HSUP = false;     // im letzten Takt war HA weg
var HSE = null;       // Diagnose (Script.Eval »HSE«): letzter Fehler
var HSHO = 0;         // HA zurück: bis hierhin auf die Übernahme durch den Manager warten (0 = keine offen)
var HOLD = 180;       // s – länger als zwei Herzschläge des Managers
Timer.clear(RT);

function hsBtn(s, b, ev) {
  // Dimmschalter: Taste*1000 + 0 gedrückt / 1 gehalten / 2 kurz losgelassen / 3 lang losgelassen
  // Hue Tap (ZGP): 34, 16, 17, 18 = Taste 1–4
  var btn = 0;
  var code = 2;
  if (ev >= 1000) { btn = Math.floor(ev / 1000); code = ev % 1000; }
  else if (ev === 34) btn = 1; else if (ev === 16) btn = 2; else if (ev === 17) btn = 3; else if (ev === 18) btn = 4;
  if (btn === 2 || btn === 3) {
    // Heller/dunkler bei jedem gesehenen Drücken/Halten; ein Loslassen nur, wenn das Drücken verpasst wurde
    if (code === 0 || code === 1) { HSP[s.id] = btn; act(b, btn === 2 ? "up" : "down"); }
    else if (HSP[s.id] !== btn) act(b, btn === 2 ? "up" : "down");
    if (code >= 2) HSP[s.id] = 0;
    return;
  }
  // Ein/Aus erst beim Loslassen (sonst doppelt, wenn Drücken und Loslassen beide gesehen werden)
  if (code < 2) return;
  if (btn === 1) act(b, "on");
  else if (btn === 4) act(b, "off");
}

function hsMotion(s, b, p) {
  var was = HSL[s.id];
  HSL[s.id] = p;
  if (was === undefined || was === p) return;
  if (p) {
    if (HSON[b.n]) { HSOFF[b.n] = 0; return; }          // schon an: Ausschalten abbrechen
    if (s.ll && HSD[s.ll] === false) return;              // hell genug
    HSON[b.n] = true;
    HSOFF[b.n] = 0;
    act(b, "on");
  } else if (HSON[b.n]) HSOFF[b.n] = now() + s.off;
}

function hsResult(s, r) {
  HSB = false;
  if (!r || r.code !== 200) { HSE = [s.id, r && r.code]; return; }
  var st = null;
  try { st = JSON.parse(r.body).state; } catch (e) { HSE = [s.id, "json"]; return; }
  if (!st) return;
  if (s.m === "l") { HSD[s.id] = st.dark === true; return; }
  var b = CFG.b[s.b];
  if (s.m === "m") { hsMotion(s, b, st.presence === true); return; }
  var prev = HSL[s.id];
  HSL[s.id] = st.lastupdated;
  if (prev !== undefined && prev !== st.lastupdated && typeof st.buttonevent === "number") hsBtn(s, b, st.buttonevent);
}

function hsTick() {
  HSTK++;
  if (HSTK % 40 === 0) refresh();
  var t = now();
  for (var k in HSOFF) {
    if (HSOFF[k] && t >= HSOFF[k]) { HSOFF[k] = 0; HSON[k] = false; act(CFG.b[k], "off"); }
  }
  if (!haDown()) {
    if (HSUP) {
      // HA ist zurück: Ausgangswerte vergessen und auf die Übernahme durch den Manager warten (hsTake)
      HSUP = false;
      HSL = {};
      HSP = {};
      HSHO = t + HOLD;
    }
    if (HSHO && t >= HSHO) {
      // Keine Übernahme: vom Melder eingeschaltetes Licht läuft selbst aus, damit nichts ewig brennt
      HSHO = 0;
      for (var j in HSON) if (HSON[j] && !HSOFF[j]) HSOFF[j] = t + 60;
    }
    return;
  }
  HSUP = true;
  if (HSB) return;
  // nächsten fälligen Sensor wählen (Helligkeit nur alle 60 s)
  var s = null;
  for (var i = 0; i < HS.length; i++) {
    var c = HS[HSI];
    HSI = (HSI + 1) % HS.length;
    if (c.m === "l" && t - (HSLT[c.id] || 0) < 60) continue;
    s = c;
    break;
  }
  if (!s) return;
  if (s.m === "l") HSLT[s.id] = t;
  HSB = true;
  Shelly.call("HTTP.GET", { url: CFG.hue + "sensors/" + s.id, ssl_ca: "*", timeout: 4 }, function (r) { hsResult(s, r); });
}
// Übergabe an HA (der Manager ruft das per Script.Eval nach jedem Herzschlag): vom Melder
// eingeschaltete Belegungen samt Restzeit abgeben – danach schaltet das Script sie nicht mehr aus.
// Ergebnis »[[Belegung, Restzeit s], …]«, -1 = noch keine Aus-Zeit; leer, solange HA als weg gilt.
function hsTake() {
  if (haDown() || !HSHO) return "";
  var t = now();
  var o = "";
  for (var k in HSON) {
    if (HSON[k]) o += (o ? "," : "") + "[" + k + "," + (HSOFF[k] ? Math.max(0, Math.round(HSOFF[k] - t)) : -1) + "]";
  }
  HSON = {};
  HSOFF = {};
  HSHO = 0;
  return "[" + o + "]";
}

Timer.set(500, true, hsTick);
