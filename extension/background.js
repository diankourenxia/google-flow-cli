const DEFAULT_BRIDGE_URL = "http://127.0.0.1:18790";
const EXTENSION_VERSION = chrome.runtime.getManifest().version || "1.0.0";
const ALLOWED_FLOW_HOST = "flow.google.com";
const SUPPORTED_ACTIONS = [
  "tabs",
  "open_url",
  "key",
  "page.cdp",
  "page.click",
  "page.type",
  "page.upload",
];

let polling = false;
let clientId = "";
let attachedTabs = new Set();
let state = {
  connected: false,
  bridgeUrl: DEFAULT_BRIDGE_URL,
  lastSeenAt: "",
  lastError: "",
};

function isAllowedFlowUrl(url) {
  try {
    const u = new URL(String(url || ""));
    return u.protocol === "https:" && u.hostname === ALLOWED_FLOW_HOST;
  } catch {
    return false;
  }
}

async function loadConfig() {
  const stored = await chrome.storage.local.get({
    bridgeUrl: DEFAULT_BRIDGE_URL,
    bridgeToken: "",
    clientId: "",
  });
  let cid = stored.clientId;
  if (!cid) {
    cid = `ext-${crypto.randomUUID().slice(0, 10)}`;
    await chrome.storage.local.set({ clientId: cid });
  }
  clientId = cid;
  const bridgeUrl = String(stored.bridgeUrl || DEFAULT_BRIDGE_URL).replace(/\/+$/, "");
  state.bridgeUrl = bridgeUrl;
  return { bridgeUrl, bridgeToken: String(stored.bridgeToken || "").trim(), clientId: cid };
}

function buildHeaders(token) {
  const headers = { "Content-Type": "application/json" };
  if (token) {
    headers["X-Flow-Bridge-Token"] = token;
  }
  return headers;
}

function updateBadge(ok) {
  chrome.action.setBadgeText({ text: ok ? "ON" : "" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#1B7A43" : "#6B7280" }).catch(() => {});
}

async function assertFlowTab(tabId) {
  const tab = await chrome.tabs.get(Number(tabId));
  if (!tab || !isAllowedFlowUrl(tab.url)) {
    throw new Error(`Refused: tab ${tabId} is not on https://${ALLOWED_FLOW_HOST}/`);
  }
  return tab;
}

async function ensureDebuggerAttached(tabId) {
  await assertFlowTab(tabId);
  if (attachedTabs.has(tabId)) {
    return;
  }
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
    attachedTabs.add(tabId);
  } catch (err) {
    const msg = String(err?.message || err);
    if (/already attached/i.test(msg)) {
      attachedTabs.add(tabId);
      return;
    }
    if (/another debugger/i.test(msg)) {
      throw new Error("BROWSER_DEBUGGER_OCCUPIED: close DevTools on the Flow tab and retry.");
    }
    throw err;
  }
}

chrome.debugger.onDetach.addListener((source) => {
  if (source?.tabId != null) {
    attachedTabs.delete(source.tabId);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  attachedTabs.delete(tabId);
});

async function sendCdp(tabId, method, params = {}) {
  await ensureDebuggerAttached(tabId);
  return chrome.debugger.sendCommand({ tabId }, method, params);
}

async function handlePageUpload(args) {
  const tabId = Number(args.tabId);
  const files = Array.isArray(args.files) ? args.files.map(String) : [];
  const triggerCode = String(args.triggerCode || "");
  const timeoutMs = Number(args.timeoutMs || 15000);
  if (!files.length) {
    throw new Error("page.upload requires a non-empty files array");
  }
  await ensureDebuggerAttached(tabId);
  await sendCdp(tabId, "Page.enable", {});
  await sendCdp(tabId, "DOM.enable", {});

  let onEvent = null;
  let timer = null;
  const chooserPromise = new Promise((resolve, reject) => {
    onEvent = (source, method, params) => {
      if (source?.tabId === tabId && method === "Page.fileChooserOpened") {
        cleanup();
        resolve(params || {});
      }
    };
    const cleanup = () => {
      if (timer) clearTimeout(timer);
      if (onEvent) chrome.debugger.onEvent.removeListener(onEvent);
      onEvent = null;
      timer = null;
    };
    chrome.debugger.onEvent.addListener(onEvent);
    timer = setTimeout(() => {
      cleanup();
      reject(new Error(`Timed out waiting for Page.fileChooserOpened (${timeoutMs}ms)`));
    }, timeoutMs);
  });

  await sendCdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: true });
  try {
    const evalRes = await sendCdp(tabId, "Runtime.evaluate", {
      expression: triggerCode,
      userGesture: true,
      awaitPromise: false,
      returnByValue: true,
    });
    if (evalRes?.exceptionDetails) {
      throw new Error(evalRes.exceptionDetails.text || "Upload trigger exception");
    }
    const chooser = await chooserPromise;
    const backendNodeId = Number(chooser?.backendNodeId);
    if (!Number.isFinite(backendNodeId)) {
      throw new Error("Page.fileChooserOpened did not include backendNodeId");
    }
    await sendCdp(tabId, "DOM.setFileInputFiles", { backendNodeId, files });
    return { uploaded: files.length };
  } finally {
    await sendCdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: false }).catch(() => {});
  }
}

async function handleExecute(innerAction, args) {
  const tabId = Number(args.tabId);
  if (innerAction === "page.cdp") {
    const result = await sendCdp(tabId, String(args.method || ""), args.params || {});
    return { result: { result } };
  }
  if (innerAction === "page.click") {
    const x = Number(args.x);
    const y = Number(args.y);
    for (const type of ["mouseMoved", "mousePressed", "mouseReleased"]) {
      const params = { type, x, y };
      if (type !== "mouseMoved") {
        params.button = "left";
        params.clickCount = 1;
      }
      await sendCdp(tabId, "Input.dispatchMouseEvent", params);
    }
    return { clicked: { x, y } };
  }
  if (innerAction === "page.type") {
    const text = String(args.text || "");
    await sendCdp(tabId, "Input.insertText", { text });
    return { typed: text.length };
  }
  if (innerAction === "page.upload") {
    return handlePageUpload(args);
  }
  throw new Error(`Unsupported execute action: ${innerAction}`);
}

async function handleCommand(cmd) {
  const action = String(cmd.action || "");
  const args = cmd.args || {};

  if (action === "tabs") {
    const tabs = await chrome.tabs.query({ url: "https://flow.google.com/*" });
    return {
      tabs: tabs.map((t) => ({ id: t.id, url: t.url || "", title: t.title || "", active: Boolean(t.active) })),
    };
  }
  if (action === "open_url") {
    const url = String(args.url || "https://flow.google.com/");
    if (!isAllowedFlowUrl(url)) {
      throw new Error(`Only https://${ALLOWED_FLOW_HOST}/ URLs are allowed`);
    }
    const tab = await chrome.tabs.create({ url, active: false });
    return { tab: { id: tab.id, url: tab.url || url } };
  }
  if (action === "key") {
    const tabId = Number(args.tabId);
    const key = String(args.key || "");
    const keyCodeMap = { Escape: 27, Backspace: 8, Enter: 13, ArrowLeft: 37, ArrowRight: 39 };
    const vk = keyCodeMap[key] || 0;
    const base = { key, code: key, ...(vk ? { windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk } : {}) };
    await sendCdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", ...base });
    await sendCdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", ...base });
    return { key };
  }
  if (action === "execute") {
    return handleExecute(String(args.action || ""), args.args || {});
  }
  throw new Error(`Unsupported bridge action: ${action}`);
}

async function pollLoop() {
  if (polling) return;
  polling = true;
  try {
    while (true) {
      const cfg = await loadConfig();
      try {
        const resp = await fetch(`${cfg.bridgeUrl}/ext/poll`, {
          method: "POST",
          headers: buildHeaders(cfg.bridgeToken),
          body: JSON.stringify({
            clientId: cfg.clientId,
            extensionVersion: EXTENSION_VERSION,
            supportedActions: SUPPORTED_ACTIONS,
            waitSec: 22,
          }),
        });
        if (!resp.ok) {
          throw new Error(`Bridge HTTP ${resp.status}`);
        }
        const data = await resp.json();
        state.connected = true;
        state.lastSeenAt = new Date().toISOString();
        state.lastError = "";
        updateBadge(true);

        if (data?.command) {
          const cmd = data.command;
          let reply;
          try {
            const result = await handleCommand(cmd);
            reply = { id: cmd.id, ok: true, result };
          } catch (err) {
            reply = { id: cmd.id, ok: false, error: String(err?.message || err) };
          }
          await fetch(`${cfg.bridgeUrl}/ext/result`, {
            method: "POST",
            headers: buildHeaders(cfg.bridgeToken),
            body: JSON.stringify(reply),
          }).catch(() => {});
        }
      } catch (err) {
        state.connected = false;
        state.lastError = String(err?.message || err);
        updateBadge(false);
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  } finally {
    polling = false;
  }
}

chrome.alarms.create("keepalive", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => {
  pollLoop();
});

chrome.runtime.onInstalled.addListener(() => {
  pollLoop();
});

chrome.runtime.onStartup.addListener(() => {
  pollLoop();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "getStatus") {
    loadConfig().then((cfg) => {
      sendResponse({ ...state, bridgeUrl: cfg.bridgeUrl, clientId: cfg.clientId, hasToken: Boolean(cfg.bridgeToken) });
    });
    return true;
  }
  if (msg?.type === "saveConfig") {
    chrome.storage.local
      .set({
        bridgeUrl: String(msg.bridgeUrl || DEFAULT_BRIDGE_URL).replace(/\/+$/, ""),
        bridgeToken: String(msg.bridgeToken || "").trim(),
      })
      .then(() => {
        pollLoop();
        sendResponse({ ok: true });
      });
    return true;
  }
  return false;
});

pollLoop();
