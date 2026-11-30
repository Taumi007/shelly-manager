// Tab »Virtuell«: virtuelle Geräte (Master/Slave, Lichtgruppe, Thermostat, Hygrostat …) anlegen und verwalten.
// Das Formular entsteht aus dem Typ-Katalog des Backends (Rollen + Optionen) – neue Typen brauchen hier keinen Code.
import { modal } from "./dialogs.js";
import { MDI, fmtAgo, h, icon, spinner } from "./util.js";

const LEVEL = { ok: [MDI.ok, "ok"], info: [MDI.info, "muted"], warn: [MDI.alert, "sev-warning"], error: [MDI.error, "sev-error"] };
const loading = (text) => h("p", { class: "row muted small" }, spinner(16), text);
const errText = (err) => String(err?.message ?? err);
const memberId = (m) => (m.mac ? `${m.mac}|${m.key}` : `ent|${m.entity_id}`);
// Rolle nur zeigen, wenn die zugehörige Option passt (z. B. Befeuchter nur bei Betriebsart »Befeuchten«/»Beides«)
const roleActive = (role, opts) => Object.entries(role.show_if ?? {}).every(([k, vals]) => vals.includes(opts?.[k]));

export function virtualView(panel) {
  const root = h("div", { class: "view" }, h("p", { class: "empty" }, "Lade …"));
  load();
  return root;

  async function load() {
    let res;
    try {
      res = await panel.hass.callWS({ type: "shelly_manager/virtual/list" });
    } catch (err) {
      root.replaceChildren(h("p", { class: "empty sev-error" }, errText(err)));
      return;
    }
    const types = Object.fromEntries(res.types.map((t) => [t.key, t]));
    root.replaceChildren(h("div", { class: "presets" },
      h("div", { class: "row wrap", style: { gridColumn: "1 / -1" } },
        h("p", { class: "muted small grow", style: { margin: 0 } },
          "Virtuelle Geräte verbinden mehrere Shellys zu einer Funktion. Die Logik läuft als Script direkt auf einem Shelly – " +
          "auch wenn Home Assistant nicht erreichbar ist. In HA erscheint jedes virtuelle Gerät mit einem Schalter »Automatik« " +
          "und je nach Typ als Thermostat oder Luftbefeuchter."),
        h("button", { class: "btn primary", onclick: () => wizard(panel, res.types, null, load) }, "Neues virtuelles Gerät …")),
      ...(res.items.length ? res.items.map((vd) => itemCard(panel, vd, types[vd.type], res.types, load))
        : [h("p", { class: "empty", style: { gridColumn: "1 / -1" } }, "Noch keine virtuellen Geräte.")])));
  }
}

function memberLabel(panel, m) {
  if (!m) return "–";
  if (!m.mac) return m.entity_id;
  const r = panel.byMac.get(m.mac);
  if (!r) return `${m.mac} ${m.key}`;
  const c = (r.channels ?? []).find((x) => x.key === m.key);
  const multi = (r.channels ?? []).filter((x) => ["switch", "light", "pm1"].includes(x.component)).length > 1;
  const ch = c && multi ? (c.names?.ha_full ?? c.names?.shelly ?? m.key) : null;
  if (m.key?.startsWith("temperature") || m.key?.startsWith("humidity")) return `${r.name} (${m.key})`;
  return ch ?? r.name;
}

function itemCard(panel, vd, type, allTypes, reload) {
  const st = vd.state ?? {};
  const deploy = Object.entries(vd.deploy ?? {});
  const errors = [vd.plan_error, vd.error, ...deploy.map(([, d]) => d.error)].filter(Boolean);
  const hook = vd.webhook;
  const status = errors.length ? h("span", { class: "sev-error small" }, icon(MDI.error, 14), errors[0])
    : vd.deployed ? h("span", { class: "ok small" }, icon(MDI.ok, 14), `übertragen ${fmtAgo(Math.max(...deploy.map(([, d]) => d.deployed_at ?? 0)))}`)
      : h("span", { class: "sev-warning small" }, icon(MDI.alert, 14), "noch nicht übertragen");
  const opts = { ...Object.fromEntries((type?.options ?? []).map((o) => [o.key, o.default])), ...vd.options };
  const members = (type?.roles ?? []).filter((role) => roleActive(role, opts)).map((role) => {
    const val = vd.members?.[role.key];
    const list = Array.isArray(val) ? val : (val ? [val] : []);
    return h("div", { class: "small" }, h("span", { class: "muted" }, `${role.label}: `), list.map((m) => memberLabel(panel, m)).join(", ") || "–");
  });
  const modes = Object.entries(vd.modes ?? {});
  const regulator = modes.length > 0;

  async function setState(changes) {
    try {
      await panel.hass.callWS({ type: "shelly_manager/virtual/state", vd_id: vd.id, changes });
      panel.toast("Übertragen", "ok");
    } catch (err) {
      panel.toast(errText(err), "error");
    }
    reload();
  }

  const controls = h("div", { class: "row wrap small" },
    h("label", { class: "row" }, h("input", { type: "checkbox", checked: st.en !== false, onchange: (e) => setState({ en: e.target.checked }) }), "Automatik"),
    regulator ? h("select", { onchange: (e) => setState({ md: e.target.value }) },
      modes.map(([k, l]) => h("option", { value: k, selected: st.md === k }, l))) : null,
    regulator ? h("label", { class: "row" }, "Soll",
      h("input", { type: "number", step: type.key === "thermostat" ? "0.1" : "1", value: st.sp, style: { width: "72px" },
        onchange: (e) => setState({ sp: Number(e.target.value) }) }),
      type.key === "thermostat" ? "°C" : "%") : null);

  return h("div", { class: "pcard" },
    h("h3", {}, icon(MDI.chip, 18), h("span", { class: "grow" }, vd.name), h("span", { class: "muted small" }, type?.label ?? vd.type)),
    ...members,
    status,
    hook && !hook.ok ? h("span", { class: "sev-warning small" }, icon(MDI.alert, 14), hook.error ?? "Webhook am Sensor fehlt") : null,
    controls,
    h("div", { class: "row wrap" },
      h("button", { class: "btn", onclick: () => wizard(panel, allTypes, vd, reload) }, "Bearbeiten …"),
      h("button", { class: "btn", onclick: () => redeploy(panel, vd, reload) }, "Erneut übertragen"),
      hook && !hook.ok ? h("button", { class: "btn", onclick: () => sensorDialog(panel, vd, reload) }, "Sensor einrichten …") : null,
      h("button", { class: "btn", onclick: () => diagDialog(panel, vd) }, "Diagnose"),
      h("span", { class: "grow" }),
      h("button", { class: "btn danger", onclick: () => removeDialog(panel, vd, reload) }, "Entfernen …")));
}

async function redeploy(panel, vd, reload) {
  const dlg = modal(panel, { title: `${vd.name} übertragen`, body: loading("Übertrage Script …") });
  try {
    const res = await panel.hass.callWS({ type: "shelly_manager/virtual/deploy", vd_id: vd.id });
    dlg.setBody(resultView(panel, res));
    if (Object.values(res.webhooks ?? {}).some((w) => w.pending)) {
      dlg.setActions([{ label: "Schließen" }, { label: "Sensor einrichten …", primary: true, onclick: () => sensorDialog(panel, vd, reload) }]);
    } else dlg.setActions([{ label: "Schließen", primary: true }]);
  } catch (err) {
    dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
    dlg.setActions([{ label: "Schließen" }]);
  }
  reload();
}

function resultView(panel, res) {
  const rows = [];
  for (const [mac, r] of Object.entries(res.scripts ?? {})) {
    const name = panel.byMac.get(mac)?.name ?? mac;
    rows.push(h("div", { class: `row small ${r.ok ? "ok" : "sev-error"}` }, icon(r.ok ? MDI.ok : MDI.error, 14),
      r.ok ? `Script auf ${name} läuft (${r.size} Zeichen)` : `${name}: ${r.error}`));
  }
  for (const [mac, w] of Object.entries(res.webhooks ?? {})) {
    const name = panel.byMac.get(mac)?.name ?? mac;
    rows.push(h("div", { class: `row small ${w.ok ? "ok" : (w.pending ? "sev-warning" : "sev-error")}` }, icon(w.ok ? MDI.ok : MDI.alert, 14),
      w.ok ? `Webhook am Sensor ${name} eingerichtet` : (w.pending ? `${name} schläft – Webhook wird eingerichtet, sobald er wach ist (Taste drücken)` : `${name}: ${w.error}`)));
  }
  return h("div", { class: "form" }, ...rows);
}

function sensorDialog(panel, vd, reload) {
  const dlg = modal(panel, { title: "Sensor einrichten",
    body: h("div", { class: "form" },
      h("p", {}, "Bitte jetzt die Taste am Sensor kurz drücken, damit er aufwacht."),
      loading("Warte bis zu 3 Minuten auf den Sensor …")),
    actions: [{ label: "Abbrechen" }] });
  panel.hass.callWS({ type: "shelly_manager/virtual/sensor", vd_id: vd.id }).then((res) => {
    dlg.setBody(h("p", { class: res.ok ? "ok" : "sev-error" }, res.ok ? "Webhook eingerichtet – der Sensor meldet seine Werte jetzt direkt an das Script."
      : `Nicht eingerichtet: ${res.error}`));
    dlg.setActions([{ label: "Schließen", primary: true }]);
    reload();
  }).catch((err) => {
    dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
    dlg.setActions([{ label: "Schließen" }]);
  });
}

async function diagDialog(panel, vd) {
  const dlg = modal(panel, { title: `Diagnose: ${vd.name}`, body: loading("Frage Script ab …"), wide: true });
  try {
    const res = await panel.hass.callWS({ type: "shelly_manager/virtual/diag", vd_id: vd.id });
    dlg.setBody(h("div", { class: "form" }, ...Object.entries(res).map(([mac, d]) => h("div", {},
      h("b", {}, panel.byMac.get(mac)?.name ?? mac),
      h("pre", { class: "small mono", style: { whiteSpace: "pre-wrap", margin: "4px 0" } }, JSON.stringify(d, null, 1)))),
    h("p", { class: "muted small" }, "en = Automatik, v = letzter Messwert, age = Alter in s, src = Quelle (http/mqtt/ha/local), out = Ausgang, " +
      "p = Leistung, lv = geschalteter Zustand, lastr = letzter Aufruf [Methode, Ziel, Fehler, Meldung, Zeit]")));
  } catch (err) {
    dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
  }
}

function removeDialog(panel, vd, reload) {
  const dlg = modal(panel, { title: `${vd.name} entfernen`,
    body: h("p", {}, "Script, gespeicherter Zustand und Webhook werden von den Geräten gelöscht, das HA-Gerät mit seinen Entitäten entfernt. " +
      "Die echten Shellys bleiben unverändert."),
    actions: [{ label: "Abbrechen" }, { label: "Entfernen", danger: true, onclick: async () => {
      dlg.setBody(loading("Entferne …"));
      try {
        const res = await panel.hass.callWS({ type: "shelly_manager/virtual/remove", vd_id: vd.id });
        if (res.problems?.length) {
          dlg.setBody(h("div", {}, ...res.problems.map((p) => h("p", { class: "sev-warning small" }, p))));
          dlg.setActions([{ label: "Schließen" }]);
        } else dlg.close();
      } catch (err) {
        dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
        dlg.setActions([{ label: "Schließen" }]);
      }
      reload();
    } }] });
}

// ── Assistent ─────────────────────────────────────────────────────────────────
async function wizard(panel, types, existing, reload) {
  const dlg = modal(panel, { title: existing ? `${existing.name} bearbeiten` : "Neues virtuelles Gerät", body: loading("Lade Geräte …"), wide: true });
  let sources;
  try {
    sources = await panel.hass.callWS({ type: "shelly_manager/virtual/sources" });
  } catch (err) {
    dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
    return;
  }
  const vd = existing ? JSON.parse(JSON.stringify({ id: existing.id, type: existing.type, name: existing.name, area_id: existing.area_id,
    members: existing.members ?? {}, options: existing.options ?? {} })) : null;
  if (vd) step2(types.find((t) => t.key === vd.type), vd);
  else step1();

  function step1() {
    dlg.setBody(h("div", { class: "form" },
      h("p", { class: "small muted" }, "Welche Art von virtuellem Gerät?"),
      ...types.map((t) => h("button", { class: "wzch", style: { textAlign: "left", cursor: "pointer", background: "none", color: "inherit" },
        onclick: () => step2(t, { type: t.key, name: "", area_id: null, members: {}, options: {} }) },
      h("b", {}, t.label), h("span", { class: "small muted" }, t.description)))));
    dlg.setActions([{ label: "Abbrechen" }]);
  }

  function step2(type, v) {
    const opts = { ...Object.fromEntries(type.options.map((o) => [o.key, o.default])), ...v.options };
    v.options = opts;
    const body = h("div", { class: "form" });
    const draw = () => body.replaceChildren(...form(type, v));
    draw();
    body.addEventListener("change", (e) => { if (e.target.dataset.redraw) draw(); });
    dlg.setBody(body);
    dlg.setActions([...(existing ? [] : [{ label: "Zurück", onclick: step1 }]), { label: "Abbrechen" },
      { label: "Prüfen", primary: true, onclick: () => step3(type, v) }]);

    function form() {
      const redraw = draw;
      const out = [
        h("p", { class: "small muted" }, type.description),
        h("label", { class: "field" }, h("span", { class: "flabel" }, "Name in Home Assistant"),
          h("input", { type: "text", value: v.name, placeholder: type.label, oninput: (e) => { v.name = e.target.value; } })),
        h("label", { class: "field" }, h("span", { class: "flabel" }, "Bereich"),
          h("select", { onchange: (e) => { v.area_id = e.target.value || null; } },
            h("option", { value: "" }, "(kein Bereich)"),
            (panel.areas ?? []).map((a) => h("option", { value: a.id, selected: a.id === v.area_id }, a.name)))),
      ];
      // Optionen, von denen abhängt, welche Rollen es gibt (z. B. Betriebsart), stehen vor den Rollen
      const lead = new Set(type.roles.flatMap((r) => Object.keys(r.show_if ?? {})));
      out.push(...type.options.filter((o) => lead.has(o.key)).map((o) => optionField(o, v.options)));
      for (const role of type.roles) if (roleActive(role, v.options)) out.push(rolePicker(role, v, redraw));
      const basic = type.options.filter((o) => !o.advanced && !lead.has(o.key) && visible(o, v));
      const adv = type.options.filter((o) => o.advanced && visible(o, v));
      out.push(...basic.map((o) => optionField(o, v.options)));
      if (adv.length) out.push(h("details", {}, h("summary", {}, "Erweitert"), h("div", { class: "form" }, ...adv.map((o) => optionField(o, v.options)))));
      return out;
    }
  }

  // Optionen, die nur in bestimmten Fällen Sinn ergeben
  function visible(o, v) {
    const tr = v.options.transport;
    if (o.key === "mqtt_topic") return tr === "mqtt";
    if (o.key === "ha_relay") return tr !== "ha";
    return true;
  }

  function outputChoices(role) {
    const out = [];
    for (const d of sources.devices) {
      const r = panel.byMac.get(d.mac);
      for (const o of d.outputs) {
        const comp = o.key.split(":")[0];
        if (!role.accepts.includes(comp) || (role.need_power && !o.power)) continue;
        const label = memberLabel(panel, { mac: d.mac, key: o.key });
        out.push({ mac: d.mac, key: o.key, label: r ? label : `${label} (nicht in HA)`, sleeping: d.sleeping });
      }
    }
    return out.sort((a, b) => a.label.localeCompare(b.label, "de"));
  }

  function sensorChoices(role) {
    const out = [];
    for (const d of sources.devices) {
      for (const s of d.sensors) {
        if (!role.accepts.includes(s.key.split(":")[0])) continue;
        const name = panel.byMac.get(d.mac)?.name ?? d.mac;
        out.push({ mac: d.mac, key: s.key, entity_id: s.entity_id, label: `${name} (${s.key}${s.value != null ? `: ${s.value}` : ""})${d.sleeping ? " – Batterie" : ""}` });
      }
    }
    const kind = role.accepts.includes("temperature") ? "temperature" : "humidity";
    const ents = role.allow_entity ? sources.entities.filter((e) => e.kind === kind)
      .map((e) => ({ entity_id: e.entity_id, label: `${e.name} (${e.value})` })) : [];
    return { shelly: out.sort((a, b) => a.label.localeCompare(b.label, "de")), ents };
  }

  function rolePicker(role, v, redraw) {
    const help = role.help ? h("span", { class: "small muted" }, role.help) : null;
    if (role.kind === "sensor") {
      const { shelly, ents } = sensorChoices(role);
      const cur = v.members[role.key];
      const sel = h("select", { "data-redraw": "1", onchange: (e) => {
        const id = e.target.value;
        const c = [...shelly, ...ents].find((x) => memberId(x) === id);
        v.members[role.key] = c ? (c.mac ? { mac: c.mac, key: c.key, entity_id: c.entity_id ?? null } : { entity_id: c.entity_id }) : null;
        // Sensor ohne Shelly: nur über HA möglich
        if (c && !c.mac) v.options.transport = "ha";
      } },
      h("option", { value: "" }, "Sensor wählen …"),
      h("optgroup", { label: "Shelly-Sensoren" }, shelly.map((c) => h("option", { value: memberId(c), selected: cur && memberId(cur) === memberId(c) }, c.label))),
      ents.length ? h("optgroup", { label: "Andere HA-Sensoren (Übertragung über HA)" },
        ents.map((c) => h("option", { value: memberId(c), selected: cur && memberId(cur) === memberId(c) }, c.label))) : null);
      return h("label", { class: "field" }, h("span", { class: "flabel" }, role.label), sel, help);
    }
    const choices = outputChoices(role);
    if (role.kind === "channel") {
      const cur = v.members[role.key];
      return h("label", { class: "field" }, h("span", { class: "flabel" }, role.label),
        h("select", { "data-redraw": "1", onchange: (e) => {
          const c = choices.find((x) => memberId(x) === e.target.value);
          v.members[role.key] = c ? { mac: c.mac, key: c.key } : null;
        } }, h("option", { value: "" }, choices.length ? "Kanal wählen …" : (role.need_power ? "Kein Gerät mit Leistungsmessung gefunden" : "Keine passenden Kanäle")),
        choices.map((c) => h("option", { value: memberId(c), selected: cur && memberId(cur) === memberId(c) }, c.label))), help);
    }
    const list = Array.isArray(v.members[role.key]) ? v.members[role.key] : [];
    v.members[role.key] = list;
    const taken = new Set(list.map(memberId));
    return h("div", { class: "field" }, h("span", { class: "flabel" }, `${role.label}${role.max > 1 ? ` (bis ${role.max})` : ""}`),
      ...list.map((m, i) => h("div", { class: "row small" }, h("span", { class: "grow" }, memberLabel(panel, m)),
        h("button", { class: "icon-btn", "aria-label": "Entfernen", onclick: () => { list.splice(i, 1); redraw(); } }, icon(MDI.close, 14)))),
      list.length < role.max ? h("select", { onchange: (e) => {
        const c = choices.find((x) => memberId(x) === e.target.value);
        if (c) list.push({ mac: c.mac, key: c.key });
        redraw();
      } }, h("option", { value: "" }, "Hinzufügen …"),
      choices.filter((c) => !taken.has(memberId(c))).map((c) => h("option", { value: memberId(c) }, c.label))) : null, help);
  }

  function optionField(o, values) {
    let el;
    if (o.type === "bool") {
      return h("label", { class: "row small" }, h("input", { type: "checkbox", checked: !!values[o.key], onchange: (e) => { values[o.key] = e.target.checked; } }),
        h("span", {}, o.label, o.help ? h("div", { class: "muted" }, o.help) : null));
    }
    if (o.type === "enum") {
      el = h("select", { "data-redraw": "1", onchange: (e) => { values[o.key] = e.target.value; } },
        Object.entries(o.options).map(([k, l]) => h("option", { value: k, selected: values[o.key] === k }, l)));
    } else if (o.type === "number") {
      el = h("span", { class: "row" }, h("input", { type: "number", value: values[o.key], min: o.min ?? undefined, max: o.max ?? undefined,
        step: o.step ?? "any", style: { width: "110px" }, oninput: (e) => { values[o.key] = e.target.value === "" ? null : Number(e.target.value); } }),
      o.unit ? h("span", { class: "small muted" }, o.unit) : null);
    } else {
      el = h("input", { type: "text", value: values[o.key] ?? "", oninput: (e) => { values[o.key] = e.target.value; } });
    }
    return h("label", { class: "field" }, h("span", { class: "flabel" }, o.label), el, o.help ? h("span", { class: "small muted" }, o.help) : null);
  }

  async function step3(type, v) {
    dlg.setBody(loading("Prüfe Geräte …"));
    dlg.setActions([{ label: "Abbrechen" }]);
    let res;
    try {
      res = await panel.hass.callWS({ type: "shelly_manager/virtual/check", vd: v });
    } catch (err) {
      res = { error: errText(err) };
    }
    if (res.error) {
      dlg.setBody(h("div", { class: "form" }, h("p", { class: "sev-error" }, res.error)));
      dlg.setActions([{ label: "Zurück", primary: true, onclick: () => step2(type, v) }]);
      return;
    }
    const disable = new Map();   // "mac|id" → {mac, script_id}
    const fixable = res.devices.filter((d) => d.items.some((i) => i.fix === "fixed_ip")).map((d) => d.mac);
    const blocking = res.devices.some((d) => d.items.some((i) => i.level === "error" && i.code !== "offline"))
      || res.devices.some((d) => d.items.some((i) => i.code === "offline"));
    const body = h("div", { class: "form" },
      ...res.devices.map((d) => h("div", { class: "wzch" },
        h("div", { class: "wzch-head" }, h("b", {}, d.name), h("span", { class: "small muted" }, d.roles.join(" · "))),
        ...d.items.map((it) => {
          const [ic, cls] = LEVEL[it.level] ?? LEVEL.info;
          if (it.code === "foreign_script") {
            return h("label", { class: `row small ${cls}` }, h("input", { type: "checkbox", onchange: (e) => {
              const k = `${d.mac}|${it.script_id}`;
              if (e.target.checked) disable.set(k, { mac: d.mac, script_id: it.script_id }); else disable.delete(k);
            } }), it.text);
          }
          return h("div", { class: `row small ${cls}` }, icon(ic, 14), h("span", {}, it.text));
        }))),
      ...(res.notes ?? []).map((n) => h("p", { class: "small muted" }, n)),
      fixable.length ? h("div", { class: "row wrap" },
        h("span", { class: "small grow" }, `${fixable.length} Gerät(e) ohne feste IP. Die aktuelle Adresse lässt sich in UniFi fest reservieren – ohne Neustart, HA bleibt verbunden.`),
        h("button", { class: "btn", onclick: async (e) => {
          e.target.disabled = true;
          try {
            const r = await panel.hass.callWS({ type: "shelly_manager/virtual/fix_ip", macs: fixable });
            const bad = r.results.filter((x) => !x.ok);
            panel.toast(bad.length ? `${bad.length} Reservierung(en) fehlgeschlagen: ${bad[0].error}` : "Feste IPs reserviert", bad.length ? "error" : "ok");
          } catch (err) {
            panel.toast(errText(err), "error");
          }
          step3(type, v);
        } }, "Aktuelle IPs fest reservieren")) : null,
      blocking ? h("p", { class: "small sev-error" }, "Bitte zuerst die rot markierten Punkte beheben.") : null);
    dlg.setBody(body);
    dlg.setActions([{ label: "Zurück", onclick: () => step2(type, v) }, { label: "Abbrechen" },
      { label: "Nur speichern", disabled: blocking, onclick: () => step4(type, v, false, []) },
      { label: "Speichern und übertragen", primary: true, disabled: blocking, onclick: () => step4(type, v, true, [...disable.values()]) }]);
  }

  async function step4(type, v, deploy, disableScripts) {
    dlg.setBody(loading(deploy ? "Speichere und übertrage …" : "Speichere …"));
    dlg.setActions([]);
    try {
      const res = await panel.hass.callWS({ type: "shelly_manager/virtual/save", vd: v, deploy, disable_scripts: disableScripts });
      v.id = res.id;
      dlg.setBody(h("div", { class: "form" },
        h("p", { class: "ok" }, icon(MDI.ok, 16), ` ${v.name || type.label} gespeichert.`),
        deploy ? resultView(panel, res) : h("p", { class: "small muted" }, "Noch nicht übertragen."),
        h("p", { class: "small muted" }, "In Home Assistant erscheint ein Gerät mit diesem Namen (Schalter »Automatik"
          + (type.entities.includes("climate") ? "« und Thermostat)." : type.entities.includes("humidifier") ? "« und Luftbefeuchter/-entfeuchter)." : "«)."))));
      const pending = Object.values(res.webhooks ?? {}).some((w) => w.pending);
      dlg.setActions(pending ? [{ label: "Später" }, { label: "Sensor einrichten …", primary: true, onclick: () => sensorDialog(panel, { ...v }, reload) }]
        : [{ label: "Schließen", primary: true }]);
    } catch (err) {
      dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
      dlg.setActions([{ label: "Zurück", onclick: () => step2(type, v) }, { label: "Schließen" }]);
    }
    reload();
  }
}
