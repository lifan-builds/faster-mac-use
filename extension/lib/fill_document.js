// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.

// Runs synchronously in the document that owns FMU's WeakRef registry.
// Resolve the entire batch before writing. Never search by label or retarget.
export default function fillDocument(origin, token, targets, values) {
  const store = window.__fmuStore;
  if (window !== top || location.origin !== origin || !token ||
      store?.waitDocument !== token || store.navigating) return false;
  const nodes = [];
  for (const { uid, field, formField } of targets) {
    const el = store.uidToRef.get(uid)?.deref();
    if (!el?.isConnected || el.ownerDocument !== document || el.disabled || el.readOnly ||
        !el.getClientRects().length || el.getAttribute("role") === "button" ||
        el.matches(":disabled, [aria-disabled=true], [aria-hidden=true]") ||
        getComputedStyle(el).visibility !== "visible" || getComputedStyle(el).opacity === "0" ||
        !formField || window.__fmu.fieldIdentity(el) !== formField) return false;
    const isSelect = typeof HTMLSelectElement !== "undefined" && el instanceof HTMLSelectElement;
    if (!(el instanceof HTMLInputElement && ["text", "email", "tel", "number", "password", "url"].includes(el.type))
        && !((typeof HTMLTextAreaElement !== "undefined" && el instanceof HTMLTextAreaElement) || isSelect)) return false;
    if (field === "password" && (el.type !== "password" || el.autocomplete.includes("new-password"))) return false;
    if (field === "username" && !["email", "text", "tel"].includes(el.type) && !isSelect) return false;
    nodes.push({ el, field, isSelect });
  }
  if (!nodes.length || new Set(nodes.map(n => n.el)).size !== nodes.length) return false;
  if (!values) return true;
  if (values.length !== nodes.length) return false;
  store.autofilled ||= new WeakSet();
  for (const { el } of nodes) store.autofilled.add(el);
  const expectedValues = [];
  for (const [i, { el, field, isSelect }] of nodes.entries()) {
    if (isSelect) {
      const targetVal = String(values[i] ?? "");
      const opts = Array.from(el.options || []);
      const exactOpt = opts.find(o => o.value === targetVal);
      const ciOpt = exactOpt || opts.find(
        o => o.value.toLowerCase() === targetVal.toLowerCase()
          || String(o.text || "").trim().toLowerCase() === targetVal.toLowerCase()
      );
      if (ciOpt) {
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(el, ciOpt.value);
        expectedValues.push(ciOpt.value);
      } else if (field === "username" && el.value) {
        // Pre-selected saved-username <select> (e.g. masked dropdown); keep current selection cleanly.
        expectedValues.push(el.value);
      } else {
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(el, targetVal);
        expectedValues.push(targetVal);
      }
      continue;
    }
    const proto = el instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, values[i]);
    expectedValues.push(values[i]);
  }
  for (const { el } of nodes) {
    el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
  return nodes.every(({ el }, i) => el.value === expectedValues[i]);
}
