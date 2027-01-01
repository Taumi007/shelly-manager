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
    const ip6 = st.found_host ?? st.ip6?.find((a) => a.includes(":")) ?? "";
    const hostInput = h("input", { type: "text", placeholder: "IPv6-Adresse, z. B. fd…", value: ip6, style: "width:100%" });
    // Auch ein blockierter Schritt kann eine Aktion anbieten (nicht erreichbar → IPv6 von Hand eintragen)
    const act = Object.fromEntries(st.steps.filter((s) => s.action && ["todo", "warning", "blocked"].includes(s.state)).map((s) => [s.action, s]));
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
      st.zigbee ? h("p", { class: "small muted" }, `Zigbee: ${st.zigbee.enable ? "an" : "aus"} · ${st.zigbee.network_state ?? "?"}`) : null,
      st.matter?.enable != null ? h("p", { class: "small muted" },
        `Matter: ${st.matter.enable ? "an" : "aus"} · ${st.matter.num_fabrics ?? 0} Matter-Netz(e) · ` +
        `${st.matter.commissionable ? "koppelbar" : "Kopplungsfenster zu"}` +
        (st.matter_device ? ` · in HA: ${st.matter_device.name}` : "")) : null,
      code ? h("div", { class: "small" }, h("p", {}, "Matter-Code: ", h("b", {}, code.manual_code), h("span", { class: "muted" }, ` · QR: ${code.qr_code}`))) : null,
      act.firmware ? h("p", { class: "small sev-warning" }, "Der Firmware-Wechsel nutzt dieselben Befehle wie das Webinterface (nicht in der " +
        "Shelly-API-Doku). Das Gerät startet neu und bleibt zunächst im WLAN. Skripte, BTHome und Bluetooth-Funktionen fallen weg." +
        (st.z2m_device ? " Vorher wird es aus Zigbee2MQTT abgemeldet (ohne Sperre)." : "")) : null,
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
    if (st.back?.matter) actions.push({ label: "Zurück zu Matter (WLAN) …", onclick: () => { askBack("matter"); return false; } });
    if (st.back?.zigbee) actions.push({ label: "Auf Zigbee umstellen …", danger: true, onclick: () => { askBack("zigbee"); return false; } });
    if (st.zigbee && st.zigbee.network_state !== "joined") actions.push({ label: "Über Zigbee anmelden …", onclick: () => { askBack("zigbee", true); return false; } });
    dlg.setActions(actions);
  };

  // Rückweg von der Thread-Firmware: Vorschau, was passiert, dann starten
  function askBack(target, pairOnly = false) {
    const fw = st.back?.[target] ?? {};
    const removeBox = h("input", { type: "checkbox", checked: true });
    // Wo sich das Gerät anmelden soll – nur dort wird die Anmeldung geöffnet, sonst greift womöglich ein anderes Netz zu
    const joins = Object.entries(st.zigbee_joins ?? {});
    const viaSel = h("select", {}, joins.map(([k, label]) => h("option", { value: k }, k === "hue" ? `${label} – nimmt Shellys bisher nicht an` : label)),
      h("option", { value: "none" }, "Keins – Anmeldung selbst öffnen"));
    const unblockBox = h("input", { type: "checkbox", checked: true });
    const lines = [
      pairOnly ? "Schaltet Zigbee im Gerät ein, öffnet die Anmeldung im gewählten Zigbee-Netz und lässt das Gerät suchen." : null,
      !pairOnly && st.matter_device ? (target === "zigbee"
        ? `Das Matter-Gerät »${st.matter_device.name}« wird aus HA entfernt (Zigbee kann kein Matter).`
        : h("label", {}, removeBox, ` Matter-Gerät »${st.matter_device.name}« vorher entfernen und danach neu koppeln ` +
          "(empfohlen: ob die Kopplung den Firmware-Wechsel übersteht, ist nicht dokumentiert)")) : null,
      !pairOnly && st.transport === "thread" ? "WLAN wird eingeschaltet, das Gerät startet neu und meldet sich per IPv4 – " +
        "erst dann wird die Firmware heruntergeladen (über WLAN geht das viel schneller als über Thread)." : null,
      pairOnly ? null : `Neue Firmware: ${fw.title}${fw.version ? " " + fw.version : ""}.`,
      target === "matter" ? "Danach ist es wieder ein normales WLAN-Gerät mit Matter, inklusive Skripten, BTHome und Bluetooth." : null,
      target === "matter" ? "Matter über WLAN braucht mDNS zwischen HA und dem Gerät (über Thread erledigt das der Border Router). " +
        "Ist mDNS im Gerätenetz gesperrt, klappt die Matter-Kopplung nicht – das Gerät läuft dann normal über die Shelly-Integration." : null,
      target === "zigbee" ? h("label", {}, "Anmelden an: ", viaSel) : null,
      target === "zigbee" && st.zigbee_blocked ? h("label", {}, unblockBox,
        " Gerät steht auf der Sperrliste von Zigbee2MQTT – davon nehmen (Zigbee2MQTT startet dafür kurz neu)") : null,
      target !== "zigbee" && st.z2m_device ? "Das Gerät wird vorher aus Zigbee2MQTT abgemeldet (ohne Sperre – es lässt sich später wieder anmelden)." : null,
      target === "zigbee" ? "WLAN und Zigbee laufen parallel: Shelly-Integration und Shelly Manager behalten das Gerät, " +
        "zusätzlich erscheint es in Zigbee2MQTT bzw. ZHA." : null,
      !pairOnly && st.transport === "thread" ? "Wichtig: Das gespeicherte WLAN muss stimmen. Sonst ist das Gerät nur noch mit langem Tastendruck " +
        "(Werkseinstellungen) zurückzuholen." : null,
    ].filter(Boolean);
    dlg.setBody(h("div", { class: "form" }, h("p", {}, h("b", {}, pairOnly ? "Über Zigbee anmelden" : target === "zigbee" ? "Auf Zigbee umstellen" : "Zurück zu Matter über WLAN")),
      h("ul", { class: "small" }, lines.map((l) => h("li", {}, l)))));
    dlg.setActions([
      { label: "Abbrechen", onclick: () => { draw(); return false; } },
      { label: "Starten", danger: !pairOnly, onclick: () => {
        const extra = { matter_remove: target === "zigbee" || removeBox.checked,
          ...(target === "zigbee" ? { zigbee_via: viaSel.value, z2m_unblock: !!st.zigbee_blocked && unblockBox.checked } : {}) };
        run(pairOnly ? "zigbee" : `to_${target}`, null, extra);
        return false;
      } },
    ]);
  }

  async function run(action, host, extra = {}) {
    const opId = newOpId();
    let steps;
    try {
      ({ steps } = await panel.hass.callWS({ type: "shelly_manager/thread/start", mac, action, op_id: opId, ...(host ? { host } : {}), ...extra }));
    } catch (err) {
      dlg.setBody(h("p", { class: "sev-error" }, String(err.message ?? err)));
      dlg.setActions([{ label: "Schließen" }]);
      return;
    }
    const prog = progressList(panel, steps);
    dlg.setBody(h("div", {}, h("p", { class: "small muted" }, action === "switch"
      ? "Umstellung läuft. Nach dem Neustart meldet sich das Gerät über den Border Router – das kann einige Minuten dauern."
      : action.startsWith("to_") ? "Läuft – mit zwei Neustarts und dem Firmware-Download dauert das einige Minuten. " +
        "Du kannst den Dialog schließen, der Ablauf läuft weiter." : "Läuft …"), prog.el));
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
        // Die Thread-Firmware allein stellt noch nicht um – das Gerät bleibt im WLAN, bis »Auf Thread umstellen« läuft
        if (!bad && action === "firmware") dlg.appendBody(h("p", { class: "small sev-warning" },
          "Das Gerät hat jetzt die Thread-Firmware, ist aber noch im WLAN. Nächster Schritt: »Zustand prüfen« und dann »Auf Thread umstellen«."));
        dlg.setActions([{ label: "Schließen" }, { label: "Zustand prüfen", primary: true, onclick: () => { dlg.setBody(h("p", { class: "muted" }, "Prüfe …")); load(); return false; } }]);
      }
    });
  }

  await load();
}
