const testnetGenesis = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796";
const buyer = "3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN";
const status = document.getElementById("wallet-status");
const network = document.getElementById("network");
const account = document.getElementById("account");
const connect = document.getElementById("connect");
let wallet;
let connectionRevision = 0;

function setSelection(detail) {
  window.dispatchEvent(new CustomEvent("trustmesh:wallet", {detail}));
}

function resetConnection(message) {
  connectionRevision += 1;
  status.textContent = message;
  network.textContent = "Waiting for connection";
  account.textContent = "Waiting for connection";
  setSelection(null);
}

function discover() {
  const provider = window.concordium;
  if (wallet || !provider || typeof provider.requestAccounts !== "function" ||
      typeof provider.getSelectedChain !== "function") return;
  wallet = provider;
  status.textContent = "Wallet detected. Choose the buyer account ending in yAhinuN.";
  document.getElementById("sponsored").textContent = typeof wallet.sendSponsoredTransaction === "function"
    ? "sendSponsoredTransaction available" : "sendSponsoredTransaction unavailable";
  document.getElementById("sign-only").textContent = typeof wallet.signTransaction === "function"
    ? "signTransaction detected. Its behavior is unverified." : "No supported sign-only method detected";
  wallet.on?.("accountChanged", () => resetConnection("Account changed. Choose the buyer account again."));
  wallet.on?.("accountDisconnected", () => resetConnection("Wallet disconnected."));
  wallet.on?.("chainChanged", () => resetConnection("Network changed. Choose the buyer account again."));
  connect.disabled = false;
}

connect.addEventListener("click", async () => {
  if (!wallet) return;
  resetConnection("Choose only the buyer account in the wallet popup.");
  const revision = connectionRevision;
  connect.disabled = true;
  try {
    const addresses = await wallet.requestAccounts();
    const genesis = await wallet.getSelectedChain();
    if (revision !== connectionRevision) return;
    if (genesis?.toLowerCase() !== testnetGenesis) {
      status.textContent = "Select Concordium Testnet and try again.";
      network.textContent = genesis ? "Wrong network" : "Network unavailable";
      return;
    }
    network.textContent = "Concordium Testnet";
    if (!Array.isArray(addresses) || addresses.length !== 1 || addresses[0] !== buyer) {
      status.textContent = "Choose only the buyer account ending in yAhinuN.";
      account.textContent = "Buyer account not verified";
      return;
    }
    account.textContent = buyer.slice(0, 8) + "…" + buyer.slice(-7);
    status.textContent = "Buyer account verified on Concordium Testnet. No transaction was requested.";
    setSelection({account: buyer, genesis: testnetGenesis});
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
