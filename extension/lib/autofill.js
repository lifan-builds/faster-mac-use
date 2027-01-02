// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.

import fillDocument from "./fill_document.js";

// Pin the top frame in Chrome's isolated world before touching the page registry.
export async function topDocument(tabId, origin) {
  const [frame] = await chrome.scripting.executeScript({
    target: { tabId, frameIds: [0] },
    func: () => self.origin
  });
  if (frame?.frameId !== 0 || frame.result !== origin || !frame.documentId) {
    throw new Error("Autofill document or origin mismatch");
  }
  return frame.documentId;
}

export async function prepareAutofill(tabId, url, selector) {
  const origin = new URL(url).origin;
  const documentId = await topDocument(tabId, origin);
  const [frame] = await chrome.scripting.executeScript({
    target: { tabId, documentIds: [documentId] }, world: "MAIN",
    func: options => window.__fmu.prepareAutofill(options),
    args: [{ selector, chromeTabId: tabId, documentId }]
  });
  const plan = frame?.result;
  if (frame?.frameId !== 0 || frame.documentId !== documentId ||
      plan?.chromeTabId !== tabId || plan.documentId !== documentId || new URL(plan.url).origin !== origin) {
    throw new Error("Autofill tab, document or origin mismatch");
  }
  return { url: plan.url, rawEvalValues: [plan], errors: [], lines: [] };
}

export async function handleAutofill({ tabId, origin, token, targets, documentId, values }) {
  try {
    const tab = await chrome.tabs.get(tabId);
    if (tab.id !== tabId || tab.pendingUrl || tab.discarded ||
        !/^https?:\/\//.test(tab.url) || new URL(tab.url).origin !== origin) return null;
    if (!documentId || (!values && await topDocument(tabId, origin) !== documentId)) return null;
    const [result] = await chrome.scripting.executeScript({
      target: { tabId, documentIds: [documentId] },
      world: "MAIN", func: fillDocument, args: [origin, token, targets, values || null]
    });
    if (result?.frameId !== 0 || result.documentId !== documentId || result.result !== true) return null;
    return { tabId, documentId, origin, filled: Boolean(values) };
  } catch {
    // Never forward page exceptions, Chrome errors or arguments.
    return null;
  }
}
