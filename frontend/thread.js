// Thread-Assistent: Zustand (Thread, IPv6, Matter), Umstellen, IPv6 übernehmen, Matter-Kopplung, zurück auf WLAN.
// Alles läuft über RPC – das Webinterface wird nicht gebraucht (es lädt über Thread sehr langsam).
import { doneBar, modal, newOpId, progressList } from "./dialogs.js";
import { MDI, h, icon } from "./util.js";

const STATE = {
  done: { icon: MDI.ok, cls: "ok" },
  todo: { icon: MDI.expand, cls: "sev-info" },
  warning: { icon: MDI.alert, cls: "sev-warning" },
  blocked: { icon: MDI.error, cls: "sev-error" },
  pending: { icon: MDI.clock, cls: "muted" },
  optional: { icon: MDI.info, cls: "muted" },
};

export async function threadDialog(panel, mac) {
  const dlg = modal(panel, { title: "Thread und Matter", wide: true, body: h("p", { class: "muted" }, "Frage das Gerät ab – über Thread kann das etwas dauern …"), actions: [{ label: "Schließen" }] });
  let st;
  let code = null;
  const load = async () => {
    try {
      st = await panel.hass.callWS({ type: "shelly_manager/thread/state", mac });
    } catch (err) {
      dlg.setBody(h("p", { class: "sev-error" }, String(err.message ?? err)));
      return;
    }
    draw();
  };

  const draw = () => {
    const t = st.thread ?? {};
    const hostInput = h("input", { type: "text", placeholder: "IPv6-Adresse, z. B. fd…", value: st.ip6?.[0] ?? "", style: "width:100%" });
    const act = Object.fromEntries(st.steps.filter((s) => s.action && ["todo", "warning"].includes(s.state)).map((s) => [s.action, s]));
    dlg.setBody(h("div", { class: "form" },
      h("p", {}, h("b", {}, st.name), h("span", { class: "muted small" },
        ` · ${st.transport === "thread" ? "Thread" : "WLAN"} · ${st.host ?? "keine Adresse"} · ${st.mac}`)),
      h("ul", { class: "small steps" }, st.steps.map((s) => {
        const k = STATE[s.state] ?? STATE.pending;
        return h("li", { class: k.cls }, icon(k.icon, 14), " ", s.text);
      })),
      t.status && t.status !== "disabled" ? h("p", { class: "small muted" },
        `Thread: ${t.network_name ?? "?"} · Kanal ${t.channel ?? "?"} · Rolle ${t.status} · Border Router (SRP): ${t.srp ?? "?"}` +
        (st.ip6?.length ? ` · IPv6 ${st.ip6.join(", ")}` : "")) : null,
      st.matter?.enable != null ? h("p", { class: "small muted" },
        `Matter: ${st.matter.enable ? "an" : "aus"} · ${st.matter.num_fabrics ?? 0} Matter-Netz(e) · ` +
        `${st.matter.commissionable ? "koppelbar" : "Kopplungsfenster zu"}` +
        (st.matter_device ? ` · in HA: ${st.matter_device.name}` : "")) : null,
      code ? h("div", { class: "small" }, h("p", {}, "Matter-Code: ", h("b", {}, code.manual_code), h("span", { class: "muted" }, ` · QR: ${code.qr_code}`))) : null,
      act.firmware ? h("p", { class: "small sev-warning" }, "Der Firmware-Wechsel nutzt dieselben Befehle wie das Webinterface (nicht in der " +
        "Shelly-API-Doku). Das Gerät startet neu und bleibt zunächst im WLAN. Skripte, BTHome und Bluetooth-Funktionen fallen weg.") : null,
      act.switch ? h("p", { class: "small sev-warning" }, "Beim Umstellen schaltet das Gerät WLAN ab und startet neu. Erreichbar ist es danach nur über " +
        "den Border Router (IPv6). Das Webinterface lädt über Thread sehr langsam – der Manager braucht es nicht. " +
        "Skripte, BTHome und Bluetooth-Funktionen gibt es mit der Thread-Firmware nicht.") : null,
      act.set_host || st.on_thread ? h("div", { class: "small" }, h("label", {}, "IPv6-Adresse für die Shelly-Integration"), hostInput) : null,
    ));
    const actions = [{ label: "Schließen" }, { label: "Neu prüfen", onclick: () => { dlg.setBody(h("p", { class: "muted" }, "Prüfe …")); load(); return false; } }];
    if (st.reachable && st.matter?.enable != null) actions.push({ label: "Matter-Code anzeigen", onclick: async () => {
      try { code = await panel.hass.callWS({ type: "shelly_manager/thread/code", mac }); draw(); } catch (err) { panel.toast?.(String(err.message ?? err)); }
      return false;
    } });
    if (act.firmware) actions.push({ label: "Thread-Firmware installieren", danger: true, onclick: () => { run("firmware"); return false; } });
    if (act.switch) actions.push({ label: "Auf Thread umstellen", danger: true, onclick: () => { run("switch"); return false; } });
    if (act.set_host || st.on_thread) actions.push({ label: "IPv6 übernehmen", onclick: () => { run("set_host", hostInput.value.trim()); return false; } });
    if (act.commission) actions.push({ label: "In Matter einbinden", primary: true, onclick: () => { run("commission"); return false; } });
    if (st.on_thread && st.wifi_saved) actions.push({ label: "Zurück auf WLAN", onclick: () => { run("undo"); return false; } });
    dlg.setActions(actions);
  };

  async function run(action, host) {
    const opId = newOpId();
    let steps;
    try {
      ({ steps } = await panel.hass.callWS({ type: "shelly_manager/thread/start", mac, action, op_id: opId, ...(host ? { host } : {}) }));
    } catch (err) {
      dlg.setBody(h("p", { class: "sev-error" }, String(err.message ?? err)));
      dlg.setActions([{ label: "Schließen" }]);
      return;
    }
    const prog = progressList(panel, steps);
    dlg.setBody(h("div", {}, h("p", { class: "small muted" }, action === "switch"
      ? "Umstellung läuft. Nach dem Neustart meldet sich das Gerät über den Border Router – das kann einige Minuten dauern." : "Läuft …"), prog.el));
    dlg.setActions([{ label: "Im Hintergrund weiterlaufen lassen" }]);
    let done = 0;
    let bad = 0;
    const off = panel.onOp(opId, (ev) => {
      prog.set(ev.item, ev.state, ev.error);
      if (ev.state === "done" || ev.state === "error") done++;
      if (ev.state === "error") bad++;
      if (done >= steps.length) {
        off();
        dlg.appendBody(bad ? doneBar(bad, steps.length, "") : h("div", { class: "donebar ok" }, icon(MDI.ok, 18), "Fertig."));
        dlg.setActions([{ label: "Schließen" }, { label: "Zustand prüfen", primary: true, onclick: () => { dlg.setBody(h("p", { class: "muted" }, "Prüfe …")); load(); return false; } }]);
      }
    });
  }

  await load();
}
