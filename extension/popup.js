const statusPill = document.getElementById("status-pill");
const bridgeUrlInput = document.getElementById("bridge-url");
const bridgeTokenInput = document.getElementById("bridge-token");
const metaEl = document.getElementById("meta");

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "getStatus" }, (st) => {
    if (!st) return;
    bridgeUrlInput.value = st.bridgeUrl || "http://127.0.0.1:18790";
    if (st.connected) {
      statusPill.textContent = "CONNECTED";
      statusPill.className = "pill on";
      metaEl.textContent = `Client: ${st.clientId} | Scope: flow.google.com only`;
    } else {
      statusPill.textContent = "OFFLINE";
      statusPill.className = "pill";
      metaEl.textContent = st.lastError
        ? `Bridge offline (${st.lastError}). Run: python3 bridge.py`
        : "Run python3 bridge.py in your terminal.";
    }
  });
}

document.getElementById("save-btn").addEventListener("click", () => {
  const url = bridgeUrlInput.value.trim();
  if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(url)) {
    metaEl.textContent = "Only http://127.0.0.1:<port> or http://localhost:<port> is allowed.";
    return;
  }
  chrome.runtime.sendMessage(
    { type: "saveConfig", bridgeUrl: url, bridgeToken: bridgeTokenInput.value.trim() },
    () => {
      metaEl.textContent = "Saved. Reconnecting...";
      setTimeout(refreshStatus, 600);
    },
  );
});

document.getElementById("open-flow-btn").addEventListener("click", () => {
  chrome.tabs.create({ url: "https://flow.google.com/" });
});

refreshStatus();
