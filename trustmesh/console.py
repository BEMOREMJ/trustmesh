"""Private browser rehearsal using TrustMesh's buyer workflow and fixture ports."""

from contextlib import asynccontextmanager
from os import environ
from pathlib import Path
from time import time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .catalog import CATALOG, CatalogFulfillment
from .contracts import Approval, Digest, IdentityRejected, Intent, PaymentRequest, Quote, Receipt, Record, SERVICE, Service
from .fixtures import (
    BUYER_PAYER, POLICY, PROVIDER, SPONSOR, FixtureDiscovery,
    FixturePayment, FixtureQuotes,
)
from .policy import denial_reason, digest
from .store import Store
from . import sponsor_first
from .workflow import Workflow, verified_quote

WEB = Path(__file__).with_name("console_web")


class PurchaseRules(Record):
    scenario: Literal["standard", "revoked", "over_budget"]
    cap_microccd: int = Field(gt=0, le=2**53 - 1)
    service: Service = SERVICE


class PreparedPurchase(Record):
    rules: PurchaseRules
    quote: Quote | None
    reason: str


class QuoteApproval(Record):
    quote_sha256: Digest


class FixedQuote:
    def __init__(self, quote: Quote):
        self.quote = quote

    def request_quote(self, provider, intent, now):
        return self.quote


class RehearsalPayment(FixturePayment):
    """Keep simulated settlement evidence available to the buyer's recovery port."""

    def __init__(self, store: Store):
        super().__init__()
        self.store = store

    def submit(self, request: PaymentRequest) -> Receipt:
        with self.store.transaction() as db:
            self.store.require_pending_attempt(db, request)
            receipt = super().submit(request)
            db.execute(
                "INSERT INTO rehearsal_settlements VALUES (?, ?)",
                (str(request.attempt_id), receipt.model_dump_json()),
            )
        return receipt

    def reconcile(self, request: PaymentRequest) -> Receipt | None:
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT receipt FROM rehearsal_settlements WHERE attempt_id = ?",
                (str(request.attempt_id),),
            ).fetchone()
        return Receipt.model_validate_json(row["receipt"]) if row else None


def clock() -> int:
    return int(time())


def fixture(rules: PurchaseRules, purchase_id: UUID):
    service = CATALOG[rules.service]
    task = Intent(purchase_id=purchase_id, buyer="fixture-owner", service=rules.service, inputs=service.inputs)
    policy = POLICY.model_copy(update={
        "approval": "required", "price_cap_microccd": rules.cap_microccd,
        "service": rules.service, "allowed_inputs": task.inputs,
    })
    provider = PROVIDER
    if rules.scenario == "revoked":
        provider = provider.model_copy(update={"badge": "fixture-revoked", "status": "revoked"})
    discovery = FixtureDiscovery(provider)
    quotes = FixtureQuotes(200_000 if rules.scenario == "over_budget" else service.price_microccd)
    return task, policy, discovery, quotes


def load_purchase(store: Store, purchase_id: UUID) -> PreparedPurchase:
    with store.transaction() as db:
        row = db.execute(
            "SELECT prepared FROM rehearsal_quotes WHERE purchase_id = ?", (str(purchase_id),)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "This purchase could not be found.")
    return PreparedPurchase.model_validate_json(row["prepared"])


def snapshot(store: Store, purchase_id: UUID, prepared: PreparedPurchase):
    task, policy, discovery, _ = fixture(prepared.rules, purchase_id)
    with store.transaction() as db:
        row = store.result(db, str(purchase_id))
        events = db.execute(
            "SELECT component, event, time_utc FROM events WHERE purchase_id = ? ORDER BY sequence",
            (str(purchase_id),),
        ).fetchall()
        payment_calls = db.execute(
            """SELECT COUNT(*) FROM rehearsal_settlements s
               JOIN attempts a ON a.id = s.attempt_id WHERE a.purchase_id = ?""",
            (str(purchase_id),),
        ).fetchone()[0]
    quote = prepared.quote
    reason = prepared.reason
    if reason == "approval_required" and quote and clock() >= quote.expiry:
        reason = "quote_expiry_invalid"
    result = Workflow._result(row) if row else None
    return jsonable_encoder({
        "purchase_id": purchase_id,
        "scenario": prepared.rules.scenario,
        "service": prepared.rules.service,
        "service_title": CATALOG[prepared.rules.service].title,
        "disclosure": CATALOG[prepared.rules.service].disclosure,
        "task": task.inputs,
        "provider": discovery.provider,
        "cap_microccd": policy.price_cap_microccd,
        "sponsor_cap_microccd": SPONSOR.max_fee_microccd,
        "quote": quote,
        "quote_sha256": digest(quote) if quote else None,
        "reason": result.reason if result else reason,
        "result": result,
        "events": [dict(event) for event in events],
        "payment_calls": payment_calls,
    })


@asynccontextmanager
async def lifespan(app):
    path = Path(environ.get("TRUSTMESH_PREVIEW_DB", ".preview/rehearsals.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    with store.transaction() as db:
        db.execute("CREATE TABLE IF NOT EXISTS rehearsal_quotes (purchase_id TEXT PRIMARY KEY, prepared TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS rehearsal_settlements (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(id), receipt TEXT NOT NULL
        )""")
    sponsor_first.initialize(store)
    app.state.store = store
    yield


app = FastAPI(title="TrustMesh Workspace", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
app.include_router(sponsor_first.router)


@app.get("/api/services")
def services():
    return [service.public_data(service_id) for service_id, service in CATALOG.items()]


@app.post("/api/rehearsals", status_code=201)
def prepare(rules: PurchaseRules, http: Request):
    store = http.app.state.store
    purchase_id = uuid4()
    now = clock()
    task, policy, discovery, quotes = fixture(rules, purchase_id)
    quote = None
    try:
        provider, quote = verified_quote(discovery, quotes, task, lambda: now)
        reason = denial_reason(task, provider, policy, quote, SPONSOR, None, now)
    except IdentityRejected:
        reason = "invalid_provider"
    prepared = PreparedPurchase(rules=rules, quote=quote, reason=reason)
    with store.transaction() as db:
        db.execute("INSERT INTO rehearsal_quotes VALUES (?, ?)", (str(purchase_id), prepared.model_dump_json()))
    return snapshot(store, purchase_id, prepared)


@app.get("/api/rehearsals/{purchase_id}")
def read_purchase(purchase_id: UUID, http: Request):
    store = http.app.state.store
    return snapshot(store, purchase_id, load_purchase(store, purchase_id))


@app.post("/api/rehearsals/{purchase_id}/approve")
def approve(purchase_id: UUID, approval: QuoteApproval, http: Request):
    store = http.app.state.store
    prepared = load_purchase(store, purchase_id)
    quote = prepared.quote
    if prepared.reason != "approval_required" or quote is None:
        raise HTTPException(409, "This purchase was blocked by policy.")
    if digest(quote) != approval.quote_sha256:
        raise HTTPException(409, "The quote changed. Review a fresh quote before approving.")

    task, policy, discovery, _ = fixture(prepared.rules, purchase_id)
    workflow = Workflow(store, discovery, FixedQuote(quote), RehearsalPayment(store), CatalogFulfillment(), clock)
    with store.transaction() as db:
        existing = store.result(db, str(purchase_id))
    if existing:
        workflow.recover(task)
    else:
        now = clock()
        if now >= quote.expiry:
            raise HTTPException(409, "The quote expired. Request a fresh quote.")
        owner_approval = Approval(
            approval_id=uuid4(), policy_revision=policy.revision,
            quote_sha256=approval.quote_sha256, expires_at=quote.expiry,
        )
        workflow.purchase(task, policy, BUYER_PAYER, SPONSOR, owner_approval)
    return snapshot(store, purchase_id, prepared)


@app.post("/api/rehearsals/{purchase_id}/recover")
def recover(purchase_id: UUID, http: Request):
    store = http.app.state.store
    prepared = load_purchase(store, purchase_id)
    quote = prepared.quote
    if quote:
        task, _, discovery, _ = fixture(prepared.rules, purchase_id)
        workflow = Workflow(store, discovery, FixedQuote(quote), RehearsalPayment(store), CatalogFulfillment(), clock)
        try:
            workflow.recover(task)
        except LookupError:
            raise HTTPException(409, "This purchase has no approved result yet.") from None
    return snapshot(store, purchase_id, prepared)


@app.get("/", include_in_schema=False)
@app.get("/buy/{purchase_id}", include_in_schema=False)
def storefront():
    return FileResponse(WEB / "storefront.html")


@app.get("/activity", include_in_schema=False)
@app.get("/purchase/{purchase_id}", include_in_schema=False)
@app.get("/recorded", include_in_schema=False)
def workspace():
    return FileResponse(WEB / "index.html")


@app.get("/wallet-check", include_in_schema=False)
def wallet_check():
    return FileResponse(WEB / "wallet-check.html")


@app.get("/sponsor-first", include_in_schema=False)
def sponsor_first_checkout():
    return FileResponse(WEB / "sponsor-first.html")


app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="workspace-assets")
