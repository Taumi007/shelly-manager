// Gerätewechsel-Assistent: neues Gerät übernimmt Namen, Einstellungen, Scripts, Entity-IDs und Verweise des alten
import { doneBar, modal, newOpId, progressList } from "./dialogs.js";
import { MDI, h, icon, spinner } from "./util.js";

const errText = (err) => String(err?.message ?? err);
const loading = (text) => h("p", { class: "row muted" }, spinner(16), text);
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "–");

// opts.source: {mac} | {backup_id}; opts.target: {mac} | {flow_id} – fehlendes wird im Dialog gewählt
export async function migrationDialog(panel, opts = {}) {
  const dlg = modal(panel, { title: "Gerät ersetzen", body: loading("Lade …"), wide: true });
  let backups = [];
  try {
    backups = (await panel.hass.callWS({ type: "shelly_manager/backups/list" })).backups;
  } catch { /* nur für die Auswahl */ }
  const st = { source: opts.source ?? null, target: opts.target ?? null };
  if (st.source && st.target) return preview();
  pick();

  function sourceOptions() {
    const rows = panel.rows.filter((r) => r.in_ha && r.gen !== 1 && r.mac !== st.target?.mac)
      .sort((a, b) => (a.available === false ? -1 : 0) - (b.available === false ? -1 : 0) || a.name.localeCompare(b.name, "de"));
    const inCatalog = new Set(panel.rows.map((r) => r.mac));
    // Sicherungen von Geräten, die es nicht mehr gibt (z. B. schon entfernt)
    const gone = backups.filter((b) => !inCatalog.has(b.mac) && b.complete);
    return { rows, gone };
  }

  function targetOptions() {
    const out = [];
    for (const c of panel.ble ?? []) out.push({ key: `flow:${c.flow_id}`, target: { flow_id: c.flow_id }, label: `${c.name} – Bluetooth-Fund (${c.mac})`, group: "Neu gefunden" });
    for (const r of panel.rows) {
      if (r.mac === st.source?.mac || r.gen === 1) continue;
      if (!r.in_ha && r.host) out.push({ key: r.mac, target: { mac: r.mac }, label: `${r.name} – im Netz, nicht in HA (${r.host})`, group: "Neu gefunden" });
    }
    const fresh = new Set(Object.keys(panel.newDevices ?? {}));
    for (const r of panel.rows) {
      if (!r.in_ha || r.mac === st.source?.mac || r.gen === 1) continue;
      out.push({ key: r.mac, target: { mac: r.mac }, label: `${r.name} · ${r.model ?? ""}${fresh.has(r.mac) ? " · neu eingerichtet" : ""}`,
        group: fresh.has(r.mac) ? "Neu gefunden" : "Bereits in Home Assistant" });
    }
    return out;
  }

  function pick() {
    const srcSel = !opts.source ? (() => {
      const { rows, gone } = sourceOptions();
      return h("label", { class: "field" }, h("span", { class: "flabel" }, "Altes Gerät (wird ersetzt)"),
        h("select", { onchange: (e) => {
          const v = e.target.value;
          st.source = !v ? null : v.startsWith("b:") ? { backup_id: v.slice(2) } : { mac: v };
          draw();
        } }, h("option", { value: "" }, "wählen …"),
        h("optgroup", { label: "Geräte" }, rows.map((r) => h("option", { value: r.mac, selected: st.source?.mac === r.mac },
          `${r.name} · ${r.model ?? ""}${r.available === false ? " · offline" : ""}`))),
        gone.length ? h("optgroup", { label: "Aus Sicherung (Gerät nicht mehr vorhanden)" }, gone.map((b) => h("option", { value: `b:${b.id}`,
          selected: st.source?.backup_id === b.id }, `${b.name ?? b.mac} · ${b.model ?? ""} · ${when(b.ts)}`))) : null));
    })() : null;
    const tgtSel = !opts.target ? (() => {
      const items = targetOptions();
      const groups = [...new Set(items.map((i) => i.group))];
      return h("label", { class: "field" }, h("span", { class: "flabel" }, "Neues Gerät"),
        h("select", { onchange: (e) => { st.target = items.find((i) => i.key === e.target.value)?.target ?? null; draw(); } },
          h("option", { value: "" }, "wählen …"),
          groups.map((g) => h("optgroup", { label: g }, items.filter((i) => i.group === g).map((i) => h("option", {
            value: i.key, selected: (st.target?.flow_id && i.key === `flow:${st.target.flow_id}`) || (st.target?.mac && i.key === st.target.mac) }, i.label))))));
    })() : null;
    const fixed = [];
    if (opts.source) fixed.push(h("p", { class: "small" }, "Altes Gerät: ", h("b", {}, opts.source.mac ? (panel.byMac.get(opts.source.mac)?.name ?? opts.source.mac)
      : `Sicherung ${backups.find((b) => b.id === opts.source.backup_id)?.name ?? ""}`)));
    if (opts.target) fixed.push(h("p", { class: "small" }, "Neues Gerät: ", h("b", {}, opts.target.mac ? (panel.byMac.get(opts.target.mac)?.name ?? opts.target.mac)
      : (panel.ble ?? []).find((c) => c.flow_id === opts.target.flow_id)?.name ?? "Bluetooth-Fund")));
    function draw() {
      dlg.setBody(h("div", { class: "form" },
        h("p", { class: "muted small" }, "Das neue Gerät übernimmt Namen, Bereiche, Einstellungen, Scripts und die Entity-IDs des alten – " +
          "Automationen, Dashboards, Verlauf und Energie-Statistiken laufen danach einfach weiter. Funktioniert auch zwischen Modellen, " +
          "z. B. Plus Plug S → Plug M Gen3; Einstellungen, die das neue Modell nicht kennt, werden übersprungen."),
        ...fixed, srcSel, tgtSel));
      dlg.setActions([{ label: "Abbrechen" }, { label: "Weiter", primary: true, disabled: !st.source || !st.target, onclick: preview }]);
    }
    draw();
  }

  async function preview() {
    dlg.setBody(loading("Vergleiche alt und neu …"));
    dlg.setActions([{ label: "Abbrechen" }]);
    let p;
    try {
      p = await panel.hass.callWS({ type: "shelly_manager/migrate/preview", source: st.source, target: st.target });
    } catch (err) {
      dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
      dlg.setActions([{ label: "Zurück", onclick: () => (opts.source && opts.target ? dlg.close() : pick()) }, { label: "Schließen" }]);
      return;
    }
    const sel = new Set(p.steps.filter((s) => s.available && s.default).map((s) => s.id));
    const changes = p.settings?.calls ?? [];
    const ent = p.entities;
    dlg.setBody(h("div", { class: "form" },
      h("div", { class: "wzgrid" },
        h("div", { class: "wzch" }, h("span", { class: "flabel" }, "Alt"), h("b", {}, p.old.name), h("span", { class: "small muted" },
          [p.old.model, p.old.mac, p.old.reachable ? "erreichbar" : "nicht erreichbar", p.old.backup_ts ? `Sicherung ${when(p.old.backup_ts)}` : null].filter(Boolean).join(" · "))),
        h("div", { class: "wzch" }, h("span", { class: "flabel" }, "Neu"), h("b", {}, p.new.name ?? p.new.mac), h("span", { class: "small muted" },
          [p.new.model, p.new.mac, { bluetooth: "Bluetooth-Fund", network: "im Netz, noch nicht in HA", ha: "in HA" }[p.new.state],
            p.new.fw ? `Firmware ${p.new.fw}${p.new.fw_update ? ` (Update ${p.new.fw_update})` : ""}` : null].filter(Boolean).join(" · ")))),
      ...(p.warnings ?? []).map((w) => h("p", { class: "small sev-warning" }, icon(MDI.alert, 14), " ", w)),
      p.settings ? h("details", {}, h("summary", {}, `Einstellungen: ${changes.reduce((n, c) => n + c.changes.length, 0)} Werte werden übernommen`
        + (p.settings.skipped.length ? `, ${p.settings.skipped.length} Bereiche gibt es am neuen Gerät nicht` : "")),
      h("ul", { class: "small steps" }, changes.flatMap((c) => c.changes.map((x) => h("li", {}, `${c.key} ${x.path}: `,
        h("span", { class: "muted" }, JSON.stringify(x.old)), " → ", JSON.stringify(x.new)))),
      p.settings.skipped.map((s) => h("li", { class: "muted" }, `${s.key}: ${s.reason}`))),
      ...(p.settings.notes ?? []).map((n) => h("p", { class: "small muted" }, n))) : null,
      ent ? h("details", {}, h("summary", {}, `Entitäten: ${ent.moves.length} übernehmen ihre alte Entity-ID`
        + (ent.lost.length ? `, ${ent.lost.length} ohne Gegenstück` : "") + (ent.extra.length ? `, ${ent.extra.length} neu` : "")),
      h("ul", { class: "small steps" },
        ent.moves.map((m) => h("li", {}, m.new_entity_id === m.entity_id ? m.entity_id : [h("span", { class: "muted" }, m.new_entity_id), " → ", m.entity_id])),
        ent.lost.map((m) => h("li", { class: "sev-warning" }, `${m.entity_id} – am neuen Gerät nicht vorhanden`)),
        ent.extra.map((e) => h("li", { class: "muted" }, `${e} – nur am neuen Gerät`))))
        : p.entity_count ? h("p", { class: "small muted" }, `${p.entity_count} Entitäten werden nach dem Koppeln zugeordnet.`) : null,
      h("div", { class: "rsteps small" }, p.steps.map((s) => h("label", { class: s.available ? "" : "off" },
        h("input", { type: "checkbox", checked: s.fixed || sel.has(s.id), disabled: s.fixed || !s.available,
          onchange: (e) => { e.target.checked ? sel.add(s.id) : sel.delete(s.id); } }),
        h("span", {}, s.label, s.note ? h("span", { class: "muted" }, ` – ${s.note}`) : null)))),
      h("p", { class: "small muted" }, "Das alte Gerät wird erst aus HA entfernt, wenn das neue gekoppelt, benannt und eingestellt ist. " +
        "Vorher wird immer eine Sicherung angelegt; umgeschriebene Verweise lassen sich unter »Verweise« rückgängig machen.")));
    dlg.setActions([{ label: "Zurück", onclick: () => (opts.source && opts.target ? dlg.close() : pick()) },
      { label: "Gerät ersetzen", primary: true, danger: sel.has("factory_old"), onclick: () => run(p, sel) }]);
  }

  async function run(p, sel) {
    const opId = newOpId();
    const steps = p.steps.filter((s) => s.available && (s.fixed || sel.has(s.id)));
    const prog = progressList(panel, steps.map((s) => ({ id: s.id, label: s.label })));
    dlg.setBody(h("div", {}, h("p", { class: "small muted" }, `${p.old.name} → ${p.new.name ?? p.new.mac}`), prog.el));
    const cancel = { label: "Abbrechen", danger: true, onclick: async () => {
      try {
        await panel.hass.callWS({ type: "shelly_manager/migrate/cancel", op_id: opId });
        panel.toast("Wird abgebrochen – der laufende Schritt hört an der nächsten sicheren Stelle auf.");
      } catch (err) { panel.toast(errText(err), "error"); }
    } };
    dlg.setActions([cancel, { label: "Im Hintergrund weiterlaufen lassen" }]);
    let done = 0;
    let bad = 0;
    const off = panel.onOp(opId, (ev) => {
      prog.set(ev.item, ev.state, ev.error);
      if (ev.state === "done" || ev.state === "error") done++;
      if (ev.state === "error") bad++;
      if (done >= steps.length) {
        off();
        dlg.appendBody(doneBar(bad, steps.length, "erledigt"));
        dlg.setActions([{ label: "Schließen", primary: true, onclick: () => { dlg.close(); panel.load?.(); } }]);
      }
    });
    try {
      await panel.hass.callWS({ type: "shelly_manager/migrate/start", source: st.source, target: st.target, steps: steps.map((s) => s.id), op_id: opId });
    } catch (err) {
      off();
      dlg.setBody(h("p", { class: "sev-error" }, errText(err)));
      dlg.setActions([{ label: "Schließen" }]);
    }
  }
}
