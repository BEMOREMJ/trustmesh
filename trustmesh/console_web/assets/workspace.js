const id = (value) => document.getElementById(value);
const requestButton = id("request");
const scenarioButtons = [...document.querySelectorAll("[data-scenario]")];
const dialog = id("detail");
const decisionBody = id("decision-body");
const actions = id("decision-actions");
let busy = false;

function node(tag, content, className) {
  const element = document.createElement(tag);
  if (content != null) element.textContent = content;
  if (className) element.className = className;
  return element;
}

function button(label, action, primary = false) {
  const control = node("button", label, "button" + (primary ? " primary" : ""));
  control.type = "button";
  control.addEventListener("click", action);
  return control;
}

function fields(pairs, className = "details") {
  const list = node("dl", null, className);
  for (const [name, value, code] of pairs) {
    if (value == null) continue;
    const field = node("div");
    field.append(node("dt", name), node("dd", value, code ? "code" : ""));
    list.append(field);
  }
  return list;
}

function money(units) {
  const formatted = (units / 1000000).toLocaleString("en", {
    minimumFractionDigits: 2, maximumFractionDigits: 6, useGrouping: false,
  });
  return formatted + " test CCD";
}

function showAlert(message, element = id("alert")) {
  element.textContent = message || "";
  element.hidden = !message;
}

async function api(path, payload) {
  const options = {cache: "no-store"};
  if (payload !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "TrustMesh could not complete this request.");
  }
  return response.json();
}

function setBusy(value) {
  busy = value;
  for (const target of [requestButton, ...scenarioButtons, ...actions.querySelectorAll("button"),
    ...id("detail-actions").querySelectorAll("button")]) target.disabled = value;
}

function purchasePath(item) {
  return "/api/rehearsals/" + item.purchase_id;
}

function capMicroccd() {
  const raw = id("cap").value.trim();
  if (!/^\d+(\.\d{1,6})?$/.test(raw)) return null;
  const [whole, fractional = ""] = raw.split(".");
  const value = Number(whole) * 1000000 + Number(fractional.padEnd(6, "0"));
  return value > 0 && Number.isSafeInteger(value) ? value : null;
}

async function requestQuote(scenario) {
  if (busy) return;
  showAlert();
  const cap = scenario === "standard" ? capMicroccd() : 150000;
  if (cap == null) {
    showAlert("Enter a positive spending cap in test CCD, with up to six decimal places.");
    id("cap").focus();
    return;
  }
  setBusy(true);
  try {
    const purchase = await api("/api/rehearsals", {scenario, cap_microccd: cap});
    history.pushState({}, "", "/purchase/" + purchase.purchase_id);
    renderPurchase(purchase);
    focusReview();
  } catch (error) {
    showAlert(error.message);
  } finally {
    setBusy(false);
  }
}

function focusReview() {
  const title = id("decision-title");
  title.tabIndex = -1;
  title.focus({preventScroll: true});
  const bounds = title.getBoundingClientRect();
  if (bounds.top > innerHeight - 90) title.scrollIntoView({block: "start"});
}

function setStatus(label, variant) {
  id("state").textContent = label;
  id("state").className = "status" + (variant ? " " + variant : "");
}

function timeline(progress, recorded = false) {
  const labels = ["Reserved", recorded ? "Testnet payment finalized" : "Simulated payment finalized", "Report delivered"];
  const list = node("ol", null, "timeline");
  list.setAttribute("aria-label", "Purchase timeline");
  labels.forEach((label, index) => {
    const done = progress[index];
    const row = node("li", null, done ? "done" : "");
    const marker = node("span", done ? "✓" : "·", "step-mark");
    marker.setAttribute("aria-hidden", "true");
    row.append(marker, node("span", label), node("small", done ? "Complete" : "Pending"));
    list.append(row);
  });
  id("timeline").replaceChildren(list);
}

function renderPurchase(item, reopened = false) {
  id("cap").value = String(item.cap_microccd / 1000000);
  id("title").textContent = item.service_title;
  id("request-fields").replaceWith(Object.assign(fields(item.disclosure, "task"), {id: "request-fields"}));
  const {quote, provider, result, reason} = item;
  const revoked = reason === "invalid_provider";
  const expired = reason === "quote_expiry_invalid";
  const blocked = revoked || reason === "over_budget";
  const complete = result?.state === "completed";
  const waiting = !result && reason === "approval_required";

  id("decision-title").textContent = "Purchase review";
  decisionBody.replaceChildren();
  actions.replaceChildren();
  id("timeline").replaceChildren();

  const providerCard = node("div", null, "provider");
  providerCard.append(
    node("strong", revoked ? "Provider badge revoked" : "Provider passed verification"),
    node("small", "Controlled fixture · " + provider.badge),
  );
  if (!revoked) providerCard.append(node("small", "Registered payee · " + provider.recipient));
  decisionBody.append(providerCard);
  if (quote) {
    decisionBody.append(fields([
      ["Quoted price", money(quote.price_microccd)], ["Spending cap", money(item.cap_microccd)],
    ], "terms"));
  }

  let message;
  if (blocked) {
    setStatus("Blocked before payment", "blocked");
    message = revoked
      ? "The provider’s badge was revoked. The agent stopped before requesting a quote."
      : "The quote exceeds the spending cap. The policy blocked approval and payment.";
    decisionBody.append(node("p", message, "explain"), node("p", item.payment_calls + " payment attempts"));
  } else if (waiting) {
    setStatus("Awaiting your approval", "wait");
    decisionBody.append(node("p", "Within your cap. Review the exact quote before approving.", "explain"));
    actions.append(button("Review quote", () => reviewQuote(item), true));
  } else if (expired) {
    setStatus("Quote expired", "blocked");
    decisionBody.append(node("p", "Request a fresh quote to continue.", "explain"));
  } else if (complete) {
    setStatus("Report delivered", "good");
    decisionBody.append(node("p", reopened
      ? "Reopened the saved receipt and report. No additional payment attempt."
      : "The rehearsal recorded one simulated payment and delivered the report.", "explain"));
    actions.append(button("Open report", () => showReport(item, false), true),
      button("View receipt", () => showReceipt(item, false)));
  } else {
    setStatus("Purchase pending", "wait");
    decisionBody.append(node("p", "Recover the existing attempt to check for settlement or delivery.", "explain"));
    actions.append(button("Recover purchase", () => recover(item), true));
  }
  actions.append(button("Evidence", () => showEvidence(item, false)));
  if (!blocked && !expired) {
    const events = new Set(item.events.map(({event}) => event));
    timeline(["payment_reserved", "settlement_recorded", "report_recorded"].map((event) => events.has(event)));
  }
}

function openDetail(title, content, controls = []) {
  id("detail-title").textContent = title;
  id("detail-body").replaceChildren(content);
  id("detail-actions").replaceChildren(...controls);
  dialog.showModal();
}

function reviewQuote(item) {
  const {quote, quote_sha256: hash} = item;
  const content = node("div");
  const message = node("p", "This approval is for one simulated purchase of this exact quote.", "explain");
  const error = node("div", null, "alert");
  error.role = "alert";
  error.hidden = true;
  content.append(message, fields([
    ["Service", item.service_title],
    ...item.disclosure,
    ["Price", money(quote.price_microccd)],
    ["Spending cap", money(item.cap_microccd)],
    ["Rehearsal sponsor fee cap", money(item.sponsor_cap_microccd)],
    ["Registered payee", quote.recipient],
    ["Expires", new Date(quote.expiry * 1000).toLocaleString()],
    ["Quote SHA-256", hash, true],
  ]), error);
  openDetail("Review exact quote", content, [
    button("Approve rehearsal quote", () => approve(item, error), true),
    button("Cancel", () => dialog.close()),
  ]);
}

async function approve(item, errorBox) {
  if (busy) return;
  showAlert(null, errorBox);
  setBusy(true);
  try {
    const purchase = await api(purchasePath(item) + "/approve", {quote_sha256: item.quote_sha256});
    dialog.close();
    renderPurchase(purchase);
    focusReview();
  } catch (error) {
    showAlert(error.message, errorBox);
  } finally {
    setBusy(false);
  }
}

async function recover(item) {
  if (busy) return;
  showAlert();
  setBusy(true);
  try {
    const purchase = await api(purchasePath(item) + "/recover", {});
    renderPurchase(purchase, true);
    focusReview();
  } catch (error) {
    showAlert(error.message);
  } finally {
    setBusy(false);
  }
}

function showReport(item, recorded) {
  const {report, report_sha256: hash} = item.result;
  const content = node("div", null, "report");
  const indicators = node("ul");
  report.indicators.forEach((entry) => indicators.append(node("li", entry)));
  content.append(node("p", report.limitation, "explain"), node("h3", "Indicators"), indicators,
    node("h3", "Assessment"), node("p", report.assessment),
    fields([["Report ID", report.report_id, true], ["Report SHA-256", hash, true]]));
  openDetail(recorded ? "Recorded synthetic report" : item.service_title, content);
}

function showReceipt(item, recorded) {
  const {receipt, report_sha256: hash} = item.result;
  const content = node("div");
  content.append(node("p", recorded
    ? "Captured from the original scripted Concordium Testnet purchase."
    : "Simulated receipt for the no-funds rehearsal.", "explain"), fields([
    ["Purchase ID", item.purchase_id, true],
    ["Service price", money(receipt.amount_microccd)],
    ["Sponsor fee", money(receipt.fee_microccd)],
    ["Registered payee", receipt.recipient, true],
    ["Attempt ID", receipt.attempt_id, true],
    [recorded ? "Transaction hash" : "Simulated transaction reference", receipt.tx_hash, true],
    [recorded ? "Finalized block" : "Simulated block", receipt.finalized_block, true],
    ["Quote SHA-256", receipt.quote_sha256, true],
    ["Report SHA-256", hash, true],
  ]));
  const links = [];
  if (recorded) {
    const link = node("a", "Open Testnet explorer ↗", "button");
    link.href = item.explorer;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    links.push(link);
  }
  openDetail(recorded ? "Recorded Testnet receipt" : "Rehearsal receipt", content, links);
}

function showEvidence(item, recorded) {
  const content = node("div");
  content.append(node("p", recorded
    ? "Recorded on 8 December 2026. The original buyer process verified the provider; a fresh buyer process recovered the same receipt and report."
    : "Controlled fixture. These identifiers and events come from the rehearsal.", "explain"), fields([
    ["Purchase ID", item.purchase_id, true],
    ["Provider badge", item.provider.badge, true],
    ["Registry", item.provider.registry_index + "," + item.provider.registry_subindex],
    ["Agent Card SHA-256", item.provider.card_sha256, true],
    ["Quote SHA-256", item.quote_sha256, true],
    ["Report SHA-256", item.result?.report_sha256, true],
    [recorded ? "Additional payments during recovery" : "Simulated payment attempts", recorded ? "0" : item.payment_calls],
  ]));
  openDetail("Purchase evidence", content);
}

async function renderRecorded() {
  id("workspace-link").removeAttribute("aria-current");
  id("recorded-link").setAttribute("aria-current", "page");
  id("mode").textContent = "Recorded Concordium Testnet";
  id("intro").textContent = "Reopen the original funded purchase and inspect the receipt and recovered synthetic report.";
  id("cap-field").hidden = id("setup-actions").hidden = true;
  id("recorded-meta").hidden = false;
  document.title = "Recorded Testnet Purchase | TrustMesh";
  setStatus("Loading record");
  try {
    const item = await api("/assets/recorded-purchase.json");
    id("recorded-meta").replaceChildren(fields([
      ["Purchase cap", money(item.cap_microccd)],
      ["Finalized", item.finalized_at],
      ["Purchase ID", item.purchase_id, true],
    ]));
    setStatus("Report recovered", "good");
    const provider = node("div", null, "provider");
    provider.append(node("strong", "Verified provider"),
      node("small", "Recorded badge · " + item.provider.badge),
      node("small", "Registered payee · " + item.result.receipt.recipient));
    decisionBody.replaceChildren(provider, fields([
      ["Service price", money(item.result.receipt.amount_microccd)],
      ["Sponsor fee", money(item.result.receipt.fee_microccd)],
    ], "terms"), node("p", "A fresh buyer process recovered this same receipt and report with zero additional payments.", "explain"));
    actions.replaceChildren(button("Open report", () => showReport(item, true), true),
      button("View receipt", () => showReceipt(item, true)), button("Evidence", () => showEvidence(item, true)));
    timeline([true, true, true], true);
  } catch (error) {
    setStatus("Record unavailable", "blocked");
    showAlert(error.message);
  }
}

async function renderCurrentRoute() {
  if (location.pathname === "/recorded") {
    await renderRecorded();
    return;
  }
  const match = location.pathname.match(/^\/purchase\/([a-f0-9-]{36})$/i);
  showAlert();
  if (!match) {
    id("cap").value = "0.15";
    id("title").textContent = "Westlands café location report";
    id("request-fields").replaceWith(Object.assign(fields([["Location", "Westlands"], ["Business type", "Café"]], "task"), {id: "request-fields"}));
    setStatus("Ready to request");
    decisionBody.replaceChildren(id("idle").content.cloneNode(true));
    actions.replaceChildren();
    timeline([false, false, false]);
    return;
  }
  try {
    const purchase = await api("/api/rehearsals/" + match[1]);
    renderPurchase(purchase, true);
  } catch (error) {
    setStatus("Purchase unavailable", "blocked");
    showAlert(error.message);
  }
}

requestButton.addEventListener("click", () => requestQuote("standard"));
id("cap").addEventListener("keydown", (event) => {
  if (event.key === "Enter") requestQuote("standard");
});
scenarioButtons.forEach((control) => control.addEventListener("click", () => requestQuote(control.dataset.scenario)));
id("close").addEventListener("click", () => dialog.close());
addEventListener("popstate", renderCurrentRoute);
renderCurrentRoute();
