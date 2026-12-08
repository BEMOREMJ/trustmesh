const byId = (id) => document.getElementById(id);
const form = byId("conditions");
const outcome = byId("outcome");

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function money(microccd) {
  return (microccd / 1000000).toLocaleString("en", {
    minimumFractionDigits: 2, maximumFractionDigits: 6, useGrouping: false,
  }) + " test CCD";
}

function link(text, href, className = "button") {
  const node = element("a", text, className);
  node.href = href;
  return node;
}

function fields(pairs) {
  return pairs.map(([key, value]) => {
    const entry = element("div");
    entry.append(element("dt", key), element("dd", value));
    return entry;
  });
}

function error(message) {
  const alert = byId("error");
  alert.textContent = message;
  alert.hidden = !message;
  if (message) alert.scrollIntoView({block: "nearest"});
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {cache: "no-store"} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  });
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(typeof problem.detail === "string" ? problem.detail : "TrustMesh could not complete the request.");
  }
  return response.json();
}

function showCatalog(services) {
  const cards = services.map((service) => {
    const card = element("article", null, "card");
    const footer = element("div", null, "catalog-footer");
    const control = link("Choose service", "/?service=" + encodeURIComponent(service.id));
    control.setAttribute("aria-label", "Choose " + service.title);
    footer.append(element("strong", money(service.price_microccd)), control);
    if (service.testnet_candidate) footer.append(link("Wallet checkout dry run", "/sponsor-first"));
    card.append(
      element("span", service.testnet_candidate ? "Private wallet pilot" : "Rehearsal only", "quiet-label"),
      element("h2", service.title), element("p", service.description, "explain"), footer,
    );
    return card;
  });
  byId("catalog").replaceChildren(...cards);
}

function showCheckout(title) {
  byId("catalog").hidden = true;
  byId("checkout").hidden = false;
  byId("service-title").textContent = title;
  byId("service-title").focus();
}

function readCap() {
  const raw = byId("cap").value.trim();
  if (!/^\d+(\.\d{1,6})?$/.test(raw)) return null;
  const [whole, fraction = ""] = raw.split(".");
  const value = Number(whole) * 1000000 + Number(fraction.padEnd(6, "0"));
  return value > 0 && Number.isSafeInteger(value) ? value : null;
}

function setConditions(service) {
  showCheckout(service.title);
  byId("disclosure").replaceChildren(...fields(service.disclosure));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error("");
    const spendingCap = readCap();
    if (spendingCap == null) {
      error("Enter a positive spending cap with up to six decimal places.");
      byId("cap").focus();
      return;
    }
    const submit = event.submitter;
    submit.disabled = true;
    try {
      const item = await request("/api/rehearsals", {
        scenario: "standard", service: service.id, cap_microccd: spendingCap,
      });
      history.replaceState({}, "", "/buy/" + item.purchase_id);
      showPurchase(item);
    } catch (problem) {
      error(problem.message);
    } finally {
      submit.disabled = false;
    }
  });
}

function showReport(item) {
  const report = item.result.report;
  const list = element("ul");
  list.append(...report.indicators.map((indicator) => element("li", indicator)));
  const section = element("section", null, "report");
  section.append(element("h3", "Your report"), element("p", report.limitation, "explain"),
    list, element("h3", "Recommended next step"), element("p", report.assessment));
  return section;
}

function showPurchase(item) {
  showCheckout(item.service_title);
  form.hidden = true;
  outcome.replaceChildren();
  const actions = element("div", null, "outcome-actions");
  const activity = link("View purchase activity", "/purchase/" + item.purchase_id);
  const fresh = link("Set new conditions", "/?service=" + encodeURIComponent(item.service));

  if (item.result?.state === "completed") {
    outcome.append(element("p", "Report delivered · No funds moved", "status good"), showReport(item));
  } else if (item.reason === "approval_required") {
    const terms = element("dl", null, "terms");
    terms.append(...fields([
      ["Quote", money(item.quote.price_microccd)], ["Spending cap", money(item.cap_microccd)],
      ["Fixture payee", item.quote.recipient],
      ["Expires", new Date(item.quote.expiry * 1000).toLocaleTimeString()],
    ]));
    outcome.append(element("h3", "Approve the quote"), element("p",
      "The fixture provider passed verification and the quote is within your cap. Approval simulates signing and payment.", "explain"), terms);
    const approve = element("button", "Approve rehearsal quote", "button primary");
    approve.type = "button";
    approve.addEventListener("click", async () => {
      error("");
      approve.disabled = true;
      try {
        const result = await request("/api/rehearsals/" + item.purchase_id + "/approve", {
          quote_sha256: item.quote_sha256,
        });
        showPurchase(result);
      } catch (problem) {
        error(problem.message);
      } finally {
        approve.disabled = false;
      }
    });
    actions.append(approve, fresh);
  } else {
    const status = item.reason === "over_budget"
      ? "The " + money(item.quote.price_microccd) + " quote exceeds your " + money(item.cap_microccd) + " cap."
      : item.reason === "quote_expiry_invalid"
        ? "This quote expired. Set your conditions again to get a fresh quote."
        : "Open purchase activity to see the current status.";
    outcome.append(element("h3", item.reason === "over_budget" ? "Blocked before payment" : "Purchase status"), element("p", status));
    actions.append(fresh);
  }
  actions.append(activity);
  outcome.append(actions);
}

async function run() {
  try {
    const saved = location.pathname.match(/^\/buy\/([a-f0-9-]{36})$/i);
    if (saved) {
      showPurchase(await request("/api/rehearsals/" + saved[1]));
      return;
    }
    const list = await request("/api/services");
    const selected = new URLSearchParams(location.search).get("service");
    const service = list.find((option) => option.id === selected);
    if (service) {
      setConditions(service);
    } else {
      showCatalog(list);
      if (selected) error("That service is unavailable. Choose a service from the catalog.");
    }
  } catch (problem) {
    error(problem.message);
  }
}

run();
