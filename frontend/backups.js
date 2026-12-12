// Tab »Sicherungen«: alle Sicherungen ansehen, anlegen, herunterladen, importieren und auf ein anderes Gerät übertragen
import { doneBar, modal, newOpId, progressList } from "./dialogs.js";
import { migrationDialog } from "./migration.js";
import { MDI, h, icon, spinner } from "./util.js";

const errText = (err) => String(err?.message ?? err);
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "–");

export function backupsView(panel) {
  const root = h("div", { class: "view" }, h("p", { class: "empty" }, "Lade …"));
  let filter = "";
  load();
  return root;

  async function load() {
    let res;
    try {
      res = await panel.hass.callWS({ type: "shelly_manager/backups/list" });
    } catch (err) {
      root.replaceChildren(h("p", { class: "empty sev-error" }, errText(err)));
      return;
    }
    // Nach Gerät gruppieren (neueste Sicherung zuerst)
    const groups = new Map();
    for (const b of res.backups) {
      if (!groups.has(b.mac)) groups.set(b.mac, []);
      groups.get(b.mac).push(b);
    }
    const list = h("div", { class: "form" });
    const draw = () => {
      const f = filter.trim().toLowerCase();
      const items = [...groups.entries()].filter(([mac, bs]) => !f || [mac, bs[0].name, bs[0].ha_name, bs[0].model, panel.byMac.get(mac)?.name]
        .some((x) => (x ?? "").toLowerCase().includes(f)));
      list.replaceChildren(...(items.length ? items.map(([mac, bs]) => deviceCard(mac, bs))
        : [h("p", { class: "empty" }, res.backups.length ? "Keine Treffer." : "Noch keine Sicherungen.")]));
    };
    const sel = [...panel.selected];
    root.replaceChildren(h("div", { class: "presets", style: { gridTemplateColumns: "1fr" } },
      h("div", { class: "row wrap" },
        h("p", { class: "muted small grow", style: { margin: 0 } },
          "Sicherungen enthalten die Gerätekonfiguration, Scripts, Webhooks, Zeitpläne und KVS-Werte sowie den Stand in Home Assistant " +
          "(Entity-IDs, Namen, Bereiche, Labels). Mit »Übertragen« lässt sich eine Sicherung auch auf ein anderes Gerät oder Modell einspielen."),
        h("input", { type: "search", placeholder: "Suchen …", style: { width: "200px" }, oninput: (e) => { filter = e.target.value; draw(); } }),
        h("button", { class: "btn", onclick: () => importFile() }, icon(MDI.restore, 16), "Importieren …"),
        h("button", { class: "btn primary", onclick: () => createDialog(panel, sel.length ? sel : null, load) },
          icon(MDI.restore, 16), sel.length ? `${sel.length} markierte sichern …` : "Sicherung erstellen …")),
      list));
    draw();
  }

  function deviceCard(mac, bs) {
    const r = panel.byMac.get(mac);
    const head = bs[0];
    return h("div", { class: "pcard" },
      h("h3", {}, icon(MDI.chip, 18),
        h("span", { class: "grow" }, r?.name ?? head.name ?? mac,
          h("span", { class: "muted small" }, ` · ${[head.model, mac].filter(Boolean).join(" · ")}`)),
        r ? null : h("span", { class: "small muted" }, "nicht mehr im Katalog")),
      ...bs.map((b) => h("div", { class: "row wrap small", style: { borderTop: "1px solid var(--divider-color)", paddingTop: "6px" } },
        h("span", { class: "grow" }, h("b", {}, when(b.ts)), ` · ${b.reason_label ?? ""}`,
          h("span", { class: "muted" }, ` · »${b.name ?? "ohne Namen"}« · ${b.fw ?? "?"} · ${b.entities} Entitäten`
            + (b.scripts ? ` · ${b.scripts} Scripts` : "") + (b.webhooks ? ` · ${b.webhooks} Webhooks` : "")
            + (b.schedules ? ` · ${b.schedules} Zeitpläne` : "") + (b.complete ? "" : " · ohne Gerätekonfiguration")),
          b.note ? h("span", { class: "muted" }, ` · ${b.note}`) : null),
        h("button", { class: "btn", style: { height: "28px" }, onclick: () => viewDialog(panel, b) }, "Ansehen"),
        h("button", { class: "btn", style: { height: "28px" }, onclick: () => download(panel, b) }, "Herunterladen"),
        h("button", { class: "btn", style: { height: "28px" }, disabled: !b.complete,
          onclick: () => migrationDialog(panel, { source: { backup_id: b.id } }) }, "Übertragen …"),
        h("button", { class: "icon-btn", title: "Löschen", "aria-label": "Löschen", onclick: () => removeDialog(panel, b, load) }, icon(MDI.close, 16)))));
  }

  function importFile() {
    const input = h("input", { type: "file", accept: ".json,application/json", onchange: async () => {
      const file = input.files?.[0];
      if (!file) return;
      try {
        const data = JSON.parse(await file.text());
        const res = await panel.hass.callWS({ type: "shelly_manager/backups/import", data });
        panel.toast(`Sicherung »${res.name ?? res.mac}« importiert`, "ok");
        load();
      } catch (err) {
        panel.toast(`Import fehlgeschlagen: ${errText(err)}`, "error");
      }
    } });
    input.click();
  }
}

export function createDialog(panel, macs, reload) {
  const choose = !macs;
  const picked = new Set(macs ?? []);
  const note = h("input", { type: "text", placeholder: "optional, z. B. »vor Firmware 1.5«" });
  const devices = panel.rows.filter((r) => r.gen !== 1 && (r.in_ha || r.host)).sort((a, b) => a.name.localeCompare(b.name, "de"));
  let all = false;
  const body = () => h("div", { class: "form" },
    h("label", { class: "field" }, h("span", { class: "flabel" }, "Notiz"), note),
    choose ? h("label", { class: "row small" }, h("input", { type: "checkbox", checked: all, onchange: (e) => { all = e.target.checked; dlg.setBody(body()); } }),
      `Alle ${devices.length} Geräte sichern`) : null,
    choose && !all ? h("div", { class: "field" }, h("span", { class: "flabel" }, "Geräte"),
      h("div", { style: { maxHeight: "260px", overflow: "auto" } }, devices.map((r) => h("label", { class: "row small" },
        h("input", { type: "checkbox", checked: picked.has(r.mac), onchange: (e) => { e.target.checked ? picked.add(r.mac) : picked.delete(r.mac); } }),
        r.name, h("span", { class: "muted" }, ` · ${r.model ?? ""}${r.sleeping ? " · Akku (zwischengespeichert)" : ""}`))))) : null,
    !choose ? h("ul", { class: "small steps" }, macs.map((m) => h("li", {}, panel.byMac.get(m)?.name ?? m))) : null,
    h("p", { class: "muted small" }, "Erreichbare Geräte werden direkt ausgelesen, Akku-Geräte mit dem zwischengespeicherten Stand gesichert."));
  const dlg = modal(panel, { title: "Sicherung erstellen", body: body(), wide: true,
    actions: [{ label: "Abbrechen" }, { label: "Sichern", primary: true, onclick: run }] });

  async function run() {
    const list = all ? devices.map((r) => r.mac) : [...picked];
    if (!list.length) return;
    const opId = newOpId();
    const prog = progressList(panel, list.map((m) => ({ id: m, label: panel.byMac.get(m)?.name ?? m })), opId);
    dlg.setBody(h("div", {}, prog.el));
    dlg.setActions([{ label: "Im Hintergrund weiterlaufen lassen" }]);
    try {
      const res = await panel.hass.callWS({ type: "shelly_manager/backups/create", macs: list, note: note.value || null, op_id: opId });
      dlg.appendBody(doneBar(list.length - res.created.length, list.length, "gesichert"));
    } catch (err) {
      dlg.appendBody(h("p", { class: "sev-error" }, errText(err)));
    }
    dlg.setActions([{ label: "Schließen", primary: true }]);
    reload?.();
  }
}

async function viewDialog(panel, b) {
  const dlg = modal(panel, { title: `Sicherung ${b.name ?? b.mac} – ${when(b.ts)}`, body: h("p", { class: "row muted" }, spinner(16), "Lade …"), wide: true });
  try {
    const { backup } = await panel.hass.callWS({ type: "shelly_manager/backups/get", backup_id: b.id });
    const cfg = backup.config ?? {};
    const ha = backup.ha ?? {};
    const keys = Object.keys(cfg).sort();
    const chan = keys.filter((k) => /^(switch|light|cover|input|pm1|em1?):\d+$/.test(k));
    const section = (title, content) => h("details", {}, h("summary", {}, title), content);
    const pre = (obj) => h("pre", { class: "small mono", style: { whiteSpace: "pre-wrap", maxHeight: "360px", overflow: "auto" } }, JSON.stringify(obj, null, 1));
    dlg.setBody(h("div", { class: "form" },
      h("ul", { class: "small steps" },
        h("li", {}, `Gerät: »${cfg.sys?.device?.name ?? "ohne Namen"}« · ${backup.info?.model ?? b.model ?? "?"} · Firmware ${backup.info?.ver ?? "?"} · ${backup.mac}`),
        h("li", {}, `HA: ${ha.entry_title ? `Eintrag »${ha.entry_title}«` : "nicht in HA"} · ${(ha.registry_entities ?? []).length} Entitäten · Bereich ${panel.areas?.find((a) => a.id === ha.area_id)?.name ?? "–"}`),
        chan.length ? h("li", {}, `Kanäle: ${chan.map((k) => `${k}${cfg[k]?.name ? ` »${cfg[k].name}«` : ""}`).join(", ")}`) : null,
        backup.unifi?.found ? h("li", {}, `UniFi: ${backup.unifi.name ?? "ohne Namen"}${backup.unifi.use_fixedip ? `, feste IP ${backup.unifi.fixed_ip}` : ""}`) : null,
        backup.warning ? h("li", { class: "sev-warning" }, backup.warning) : null),
      (ha.registry_entities ?? []).length ? section(`Entitäten (${ha.registry_entities.length})`,
        h("ul", { class: "small steps" }, ha.registry_entities.map((e) => h("li", {}, e.entity_id,
          h("span", { class: "muted" }, `${e.name ? ` · »${e.name}«` : ""}${e.disabled_by ? " · deaktiviert" : ""}${e.hidden_by ? " · versteckt" : ""}`))))) : null,
      (backup.scripts ?? []).length ? section(`Scripts (${backup.scripts.length})`, h("div", {}, backup.scripts.map((s) => h("div", {},
        h("b", { class: "small" }, `${s.name}${s.enable ? "" : " (aus)"}`),
        s.v === 2 && !s.complete ? h("p", { class: "small sev-warning" }, "Code unvollständig ausgelesen") : null, pre(s.code))))) : null,
      (backup.webhooks ?? []).length ? section(`Webhooks (${backup.webhooks.length})`, pre(backup.webhooks)) : null,
      (backup.schedules ?? []).length ? section(`Zeitpläne (${backup.schedules.length})`, pre(backup.schedules)) : null,
      Object.keys(backup.kvs ?? {}).length ? section(`KVS (${Object.keys(backup.kvs).length})`, pre(backup.kvs)) : null,
      section(`Gerätekonfiguration (${keys.length} Bereiche)`, pre(cfg))));
    dlg.setActions([{ label: "Herunterladen", onclick: () => download(panel, b, backup) }, { label: "Schließen", primary: true }]);
  } catch (err) {
    dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
  }
}

async function download(panel, b, full = null) {
  try {
    const backup = full ?? (await panel.hass.callWS({ type: "shelly_manager/backups/get", backup_id: b.id })).backup;
    const blob = new Blob([JSON.stringify(backup, null, 1)], { type: "application/json" });
    const a = h("a", { href: URL.createObjectURL(blob), download: `shelly-${(b.name ?? b.mac).replace(/[^\w.-]+/g, "_")}-${new Date(b.ts * 1000).toISOString().slice(0, 10)}.json` });
    panel.shadowRoot.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  } catch (err) {
    panel.toast(errText(err), "error");
  }
}

function removeDialog(panel, b, reload) {
  const dlg = modal(panel, { title: "Sicherung löschen", body: h("p", {}, `Sicherung »${b.name ?? b.mac}« vom ${when(b.ts)} endgültig löschen?`),
    actions: [{ label: "Abbrechen" }, { label: "Löschen", danger: true, onclick: async () => {
      await panel.hass.callWS({ type: "shelly_manager/backups/delete", backup_id: b.id });
      dlg.close();
      reload();
    } }] });
}
