const byId = id => document.getElementById(id);
const endpoint = "/api/sponsor-first";
const form = byId("conditions");
const output = byId("checkout-result");
let wallet = null;
let item = null;
let busy = false;

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function button(label, action, requiresWallet = false) {
  const node = element("button", label);
  node.className = "button";
  node.type = "button";
  node.disabled = requiresWallet && !wallet;
  node.addEventListener("click", action);
  return node;
}

function money(units) {
  return (units / 1000000).toLocaleString("en", {minimumFractionDigits: 2, maximumFractionDigits: 6}) + " test CCD";
}

async function request(path, body) {
  if (busy) return;
  busy = true;
  form.inert = output.inert = true;
  const error = byId("error");
  error.hidden = true;
  try {
    const response = await fetch(endpoint + path, {
      cache: "no-store",
      ...(body === undefined ? {} : {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
      }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Review the checkout details.");
    item = data;
    history.replaceState(null, "", "/sponsor-first?purchase=" + item.purchase_id);
    render();
  } catch (problem) {
    error.hidden = false;
    error.textContent = problem.message;
  } finally {
    busy = false;
    form.inert = output.inert = false;
  }
}

function render() {
  byId("get-quote").disabled = !wallet;
  if (!item) return;
  form.hidden = true;
  const path = "/" + item.purchase_id;
  output.replaceChildren(
    element("p", "Quote " + money(item.price_microccd) + " · Cap " + money(item.cap_microccd)),
    element("p", "Quoted payee " + item.payee),
    element("p", "Quote expires " + new Date(item.expiry * 1000).toLocaleTimeString()),
    element("p", "Sponsor fee cap " + money(item.fee_cap_microccd)),
    element("p", "x402 quote challenge · HTTP " + item.challenge_status),
  );
  if (item.state === "review") {
    output.append(button("Approve and reserve offline", () => {
      if (wallet) request(path + "/reserve", {...wallet, quote_sha256: item.quote_sha256});
    }, true));
    return;
  }
  output.append(element("p", "Reserved nonce " + item.reservation.nonce +
    " · Fixture fee bound " + money(item.reservation.fee_bound_microccd)));
  if (item.state === "pending") {
    output.append(
      element("h3", "Pending reconciliation"),
      element("p", "No wallet hash is available. No second payment can be offered."),
      button("Check for transaction", () => request(path + "/recover", {})),
      button("Simulate a different transaction", () => request(path + "/fixture", {outcome: "wrong_body"})),
      button("Simulate a pending transaction", () => request(path + "/fixture", {outcome: "unfinalized"})),
      button("Simulate successful fixture finality", () => request(path + "/fixture", {outcome: "finalized"})),
    );
    return;
  }
  output.append(element("h3", "Fixture report delivered"), element("p", item.report.limitation),
    ...item.report.indicators.map(line => element("p", line)),
    element("p", item.report.assessment), element("p", "Report digest " + item.report_sha256),
    element("h3", "Fixture receipt"), element("p", item.receipt.tx_hash),
    element("p", "Simulated sponsor fee " + money(item.receipt.fee_microccd)));
}

window.addEventListener("trustmesh:wallet", event => {
  wallet = event.detail;
  render();
});

form.addEventListener("submit", event => {
  event.preventDefault();
  if (!wallet) return;
  const raw = byId("cap").value.trim();
  if (!/^\d+(\.\d{1,6})?$/.test(raw)) {
    const error = byId("error");
    error.hidden = false;
    error.textContent = "Enter a spending cap in test CCD.";
    return;
  }
  const [whole, fraction = ""] = raw.split(".");
  request("/quote", {
    ...wallet, cap_microccd: Number(whole) * 1000000 + Number(fraction.padEnd(6, "0")), disclosure_allowed: true,
  });
});

const saved = new URLSearchParams(location.search).get("purchase");
if (/^[a-f\d-]{36}$/i.test(saved ?? "")) request("/" + saved);
