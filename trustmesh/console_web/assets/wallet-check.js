const testnetGenesis = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796";
const status = document.getElementById("wallet-status");
const network = document.getElementById("network");
const account = document.getElementById("account");
const connect = document.getElementById("connect");
let wallet;
let connectionRevision = 0;

function resetConnection(message) {
  connectionRevision += 1;
  status.textContent = message;
  network.textContent = "Waiting for connection";
  account.textContent = "Waiting for connection";
}

function discover() {
  const provider = window.concordium;
  if (wallet || !provider || typeof provider.connect !== "function"
      || typeof provider.getSelectedChain !== "function") return;
  wallet = provider;
  status.textContent = "Wallet detected. Connect to check the network and account.";
  document.getElementById("sponsored").textContent = typeof wallet.sendSponsoredTransaction === "function"
    ? "sendSponsoredTransaction available"
    : "sendSponsoredTransaction unavailable";
  document.getElementById("sign-only").textContent = typeof wallet.signTransaction === "function"
    ? "signTransaction detected. Its behavior is unverified."
    : "No supported sign-only method detected";
  wallet.on?.("accountChanged", () => resetConnection("Account changed. Connect again to check it."));
  wallet.on?.("accountDisconnected", () => resetConnection("Wallet disconnected."));
  wallet.on?.("chainChanged", () => resetConnection("Network changed. Connect again to check it."));
  connect.disabled = false;
}

connect.addEventListener("click", async () => {
  if (!wallet) return;
  resetConnection("Waiting for the wallet connection prompt…");
  const revision = connectionRevision;
  connect.disabled = true;
  try {
    const address = await wallet.connect();
    const genesis = await wallet.getSelectedChain();
    if (revision !== connectionRevision) return;
    if (typeof address !== "string" || !address) {
      resetConnection("The wallet returned no connected account.");
      return;
    }
    if (genesis?.toLowerCase() !== testnetGenesis) {
      status.textContent = "Select Concordium Testnet and connect again.";
      network.textContent = genesis ? "Wrong network" : "Network unavailable";
      account.textContent = "Ignored until Testnet is selected";
      return;
    }
    network.textContent = "Concordium Testnet";
    account.textContent = address.slice(0, 8) + "…" + address.slice(-6);
    status.textContent = "Testnet wallet connected. No transaction was requested.";
  } catch {
    if (revision === connectionRevision) resetConnection("Connection canceled or unavailable. Try again when the wallet is unlocked.");
  } finally {
    connect.disabled = false;
  }
});

window.addEventListener("concordium#initialized", discover, {once: true});
discover();
setTimeout(() => {
  if (!wallet) status.textContent = "No compatible wallet detected. Open this page in Chrome with Concordium Wallet for Web enabled.";
}, 3000);
