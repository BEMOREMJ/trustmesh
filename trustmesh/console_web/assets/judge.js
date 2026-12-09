const GENESIS = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796";
const byId = id => document.getElementById(id);
const result = byId("result");
const conditions = byId("conditions");
const error = byId("error");
let token;
let item;
let account;
let wallet;
let busy = false;
let polling;
let revision = 0;
let submittedHash;

function status(text) {
  byId("wallet-state").textContent = text;
}

function message(text) {
  error.textContent = text;
  error.hidden = !text;
}

function content(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

function action(label, callback, disabled = false) {
  const button = content("button", label);
  button.type = "button";
  button.className = "button";
  button.disabled = disabled;
  button.addEventListener("click", () => run(callback));
  return button;
}

const money = amount => (amount / 1e6).toLocaleString("en", {
  minimumFractionDigits: 2, maximumFractionDigits: 6,
}) + " test CCD";

async function api(path, body) {
  const connection = revision;
  const response = await fetch("/judge-api/" + path, {
    cache: "no-store",
    headers: {"Content-Type": "application/json", ...(token && {Authorization: "Bearer " + token})},
    ...(body === undefined ? {} : {method: "POST", body: JSON.stringify(body)}),
  });
  const data = await response.json().catch(() => ({}));
  if (connection !== revision) throw new Error("The wallet connection changed. Reconnect to continue.");
  if (!response.ok) {
    if (response.status === 401 && token) disconnect();
    if (response.status === 404 && (path === "checkout" || path === "wallet/challenge")) {
      throw new Error("Testnet checkout is currently unavailable.");
    }
    if (path === "authorize" && [502, 503, 504].includes(response.status)) {
      const detail = typeof data.detail === "string"
        ? data.detail.replace(/ Try again\.$/, "")
        : "Testnet checkout is temporarily unavailable.";
      const nextStep = item?.state === "pending"
        ? "If you already approved in the wallet, use Check for finality. Otherwise, click Reopen wallet approval again."
        : "Click Approve quote and open wallet again.";
      throw new Error(detail + " " + nextStep);
    }
    throw new Error(typeof data.detail === "string" ? data.detail : "Checkout is temporarily unavailable.");
  }
  return data;
}

function render() {
  clearTimeout(polling);
  byId("quote").disabled = !account;
  const state = item?.state ?? "new";
  conditions.hidden = state !== "new" && state !== "expired";
  byId("conditions-title").textContent = conditions.hidden ? "Your checkout" : "Your conditions";
  byId("connect").hidden = state === "completed";
  result.replaceChildren();
  if (state === "new" || state === "expired") return;
  result.append(
    content("h3", "Verified provider and quote"),
    content("p", "Price " + money(item.price_microccd) + " · Spending cap " + money(item.cap_microccd)),
    content("p", "Buyer wallet " + item.buyer),
    content("p", "Registry-verified payee " + item.payee),
    content("p", "Provider badge " + item.badge),
    content("p", "Agent Card SHA-256 " + item.card_sha256),
    content("p", "Quote SHA-256 " + item.quote_sha256),
  );
  const canApprove = account === item.buyer && Date.now() / 1000 < item.expiry - 10;
  if (state === "review") {
    result.append(
      content("p", "Sponsor fee estimate threshold " + money(item.fee_threshold_microccd)),
      action("Approve quote and open wallet", approve, !canApprove),
    );
    if (!canApprove && account) {
      result.append(action("Refresh checkout", reopen));
    }
    return;
  }
  result.append(content("p", "Sponsor fee estimate before wallet approval " + money(item.estimated_fee_microccd)));
  if (state === "pending") {
    result.append(
      content("h3", submittedHash ? "Waiting for finalized payment" : "Sponsor authorization ready"),
      content("p", submittedHash
        ? "Reconnect the same Testnet wallet to recover the report and receipt."
        : "Open wallet approval to continue. If you already approved in the wallet, check for finality."),
      action("Check for finality", recover),
    );
    if (canApprove && !submittedHash) result.append(action("Reopen wallet approval", approve));
    if (!canApprove && Date.now() / 1000 >= item.expiry) {
      result.append(content("p", "The wallet authorization window closed. You can still check for a finalized payment."));
    } else {
      polling = setTimeout(() => run(recover), 8000);
    }
    return;
  }
  const explorer = content("a", "View transaction on CCDExplorer");
  explorer.href = "https://ccdexplorer.io/testnet/transaction/" + item.receipt.tx_hash;
  explorer.rel = "noopener noreferrer";
  result.append(
    content("h3", "Westlands café report"),
    content("p", item.report.limitation),
    ...item.report.indicators.map(line => content("p", line)),
    content("p", item.report.assessment),
    content("p", "Report SHA-256 " + item.report_sha256),
    content("h3", "Finalized Testnet receipt"),
    content("p", "Transaction " + item.receipt.tx_hash),
    content("p", "Finalized block " + item.receipt.finalized_block),
    content("p", "Sponsor network fee " + money(item.receipt.fee_microccd)),
    explorer,
  );
}

async function run(operation) {
  if (busy) return;
  busy = true;
  byId("checkout").inert = true;
  message("");
  try {
    await operation();
  } catch (problem) {
    message(problem.message);
  } finally {
    busy = false;
    byId("checkout").inert = false;
    render();
  }
}

async function reopen() {
  item = await api("checkout");
  if (item.state === "pending") await recover();
}

async function recover() {
  item = await api("recover", submittedHash ? {tx_hash: submittedHash} : {});
}

async function approve() {
  if (!wallet || account !== item?.buyer) throw new Error("Connect your buyer wallet first.");
  if ((await wallet.getSelectedChain())?.toLowerCase() !== GENESIS || account !== item?.buyer) {
    throw new Error("Select Concordium Testnet and reconnect your buyer wallet.");
  }
  const selected = account;
  const connection = revision;
  const authorization = await api("authorize", {quote_sha256: item.quote_sha256});
  item = authorization;
  if (!authorization.authorization || account !== selected || connection !== revision) return;
  const {Transaction} = window.concordiumSDK;
  const tx = Transaction.signableFromJSON(authorization.authorization);
  if (tx.header.sender.toString() !== selected ||
      tx.header.sponsor?.account.toString() !== item.sponsor ||
      tx.payload.toAddress?.toString() !== item.payee ||
      tx.payload.amount?.microCcdAmount !== BigInt(item.price_microccd) ||
      tx.header.expiry.expiryEpochSeconds !== BigInt(item.expiry)) {
    throw new Error("The wallet transaction differs from the reviewed quote.");
  }
  try {
    // The extension compares this argument directly with its list of Base58 strings.
    const hash = await wallet.sendSponsoredTransaction(selected, tx);
    if (connection !== revision) return;
    if (typeof hash === "string" && /^[a-f0-9]{64}$/i.test(hash)) {
      submittedHash = hash.toLowerCase();
    }
  } catch (problem) {
    if (connection !== revision) return;
    if (problem?.message === "Site is not whitelisted") {
      throw new Error("Unlock Concordium Wallet and check that this site is connected to the selected Testnet account.");
    }
  }
  if (!submittedHash) {
    throw new Error("The wallet returned no transaction hash. If you already approved, use Check for finality before reopening wallet approval.");
  }
  await recover();
}

function disconnect() {
  revision += 1;
  account = undefined;
  token = undefined;
  item = undefined;
  submittedHash = undefined;
  status("Connect your wallet on Concordium Testnet.");
  render();
}

function bindWallet(provider) {
  if (wallet === provider) return;
  wallet = provider;
  for (const event of ["accountChanged", "accountDisconnected", "chainChanged"]) {
    wallet.on?.(event, disconnect);
  }
}

byId("connect").addEventListener("click", () => run(async () => {
  const provider = window.concordium;
  if (!provider || typeof provider.sendSponsoredTransaction !== "function" || typeof provider.signMessage !== "function") {
    throw new Error("Open checkout with Concordium Wallet for Web enabled.");
  }
  bindWallet(provider);
  disconnect();
  const selected = await wallet.requestAccounts();
  const connection = revision;
  if ((await wallet.getSelectedChain())?.toLowerCase() !== GENESIS) {
    throw new Error("Switch your wallet to Concordium Testnet.");
  }
  if (selected?.length !== 1) throw new Error("Select one Testnet buyer account.");
  const challenge = await api("wallet/challenge", {account: selected[0], genesis: GENESIS});
  status("Approve the wallet verification message to continue.");
  const signature = await wallet.signMessage(selected[0], challenge.message);
  if (connection !== revision) return;
  const session = await api("wallet/session", {challenge: challenge.challenge, signature});
  token = session.token;
  account = selected[0];
  status("Connected to Concordium Testnet " + account);
  await reopen();
}));

conditions.addEventListener("submit", event => {
  event.preventDefault();
  run(async () => {
    const value = byId("cap").value.trim();
    if (!/^\d+(\.\d{1,6})?$/.test(value)) throw new Error("Enter a spending cap in test CCD.");
    const [whole, fractional = ""] = value.split(".");
    const cap = Number(whole) * 1000000 + Number(fractional.padEnd(6, "0"));
    if (!Number.isSafeInteger(cap) || cap <= 0) throw new Error("Enter a valid spending cap.");
    item = await api("quote", {
      account, genesis: GENESIS, service: byId("service").value,
      cap_microccd: cap, disclosure_allowed: byId("disclosure").checked,
    });
  });
});

render();
