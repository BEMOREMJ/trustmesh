"""Durable A2A quotes and x402 v2 challenges for the single owner demo."""

import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, Response
from pydantic import HttpUrl

from .contracts import Digest, Intent, NETWORK, Quote, Record, SERVICE
from .identity import badge_for
from .provider_store import PostgresProviderStore
from .store import Store

ORIGIN = HttpUrl("https://trustmesh-provider-testnet.onrender.com/")
RECIPIENT = "3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y"
CARD = "c5169aef8060bbe50eaf36fdbcabae2f99057dcf8e124102e7037e1494c1626d"
PAYER = "3HA8HjQA6txkABZK5m7CegcafdsuhKm2E5WbPQeBhDiyAhinuN"
SPONSOR = "3GQAw764c7QCNcQrZLRLPb4ShozoMan5Lh7yCmMw2y9f76ajbT"
BADGE = badge_for(1980)
PRICE = 100_000
BUYER_CAP = 150_000


class QuoteOffer(Record):
    kind: Literal["trustmesh.quote.v1"] = "trustmesh.quote.v1"
    quote: Quote
    card_sha256: Digest
    fee_policy: Literal["sponsor_pays_network_fee"] = "sponsor_pays_network_fee"


@dataclass(frozen=True)
class PurchaseAPI:
    store: Store | PostgresProviderStore
    clock: Callable[[], int] = lambda: int(time.time())
    price_microccd: int = PRICE

    def __post_init__(self) -> None:
        with self.store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS provider_quotes ("
                       "purchase_id TEXT PRIMARY KEY, offer TEXT NOT NULL)")

    def quote(self, intent: Intent) -> QuoteOffer:
        if intent.buyer != PAYER:
            raise ValueError("unknown demo payer")
        if intent.service != SERVICE:
            raise ValueError("service unavailable on this provider")
        with self.store.transaction() as db:
            row = db.execute("SELECT offer FROM provider_quotes WHERE purchase_id = ?",
                             (str(intent.purchase_id),)).fetchone()
            if row:
                offer = QuoteOffer.model_validate_json(row["offer"])
                if offer.quote.intent != intent:
                    raise ValueError("purchase ID already bound")
                if offer.quote.expiry <= self.clock():
                    raise ValueError("quote expired. Start a new purchase.")
                return offer

            quote = Quote(
                quote_id=uuid4(), intent=intent, badge=BADGE, origin=ORIGIN,
                resource=HttpUrl(f"{ORIGIN}v1/purchases/{intent.purchase_id}/report"),
                network=NETWORK, protocol_version=2, scheme="exact", payment_flow="upfront",
                asset="CCD", price_microccd=self.price_microccd, recipient=RECIPIENT,
                sponsor=SPONSOR, expiry=self.clock() + 120,
            )
            offer = QuoteOffer(quote=quote, card_sha256=CARD)
            db.execute("INSERT INTO provider_quotes VALUES (?, ?)",
                       (str(intent.purchase_id), offer.model_dump_json()))
            return offer

    def challenge(self, purchase_id: UUID) -> Response:
        with self.store.transaction() as db:
            row = db.execute("SELECT offer FROM provider_quotes WHERE purchase_id = ?",
                             (str(purchase_id),)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        quote = QuoteOffer.model_validate_json(row["offer"]).quote
        # Leave time for the buyer to re-read finalized identity after the 402.
        timeout = min(60, quote.expiry - self.clock() - 15)
        if timeout <= 0:
            raise HTTPException(status_code=410, detail="Quote expired or too close to expiry")
        challenge = {
            "x402Version": 2,
            "resource": {"url": str(quote.resource), "mimeType": "application/json"},
            "accepts": [{
                "scheme": quote.scheme, "network": quote.network, "asset": quote.asset,
                "amount": str(quote.price_microccd), "payTo": quote.recipient,
                "maxTimeoutSeconds": timeout,
                "extra": {"feePayer": quote.sponsor, "paymentFlow": quote.payment_flow},
            }],
        }
        encoded = base64.b64encode(json.dumps(challenge, separators=(",", ":")).encode()).decode()
        return Response(status_code=402, headers={"PAYMENT-REQUIRED": encoded, "Cache-Control": "no-store"})


def configured_purchases(card_digest: str | None, token: str | None) -> PurchaseAPI | None:
    database_url = os.getenv("TRUSTMESH_PROVIDER_DATABASE_URL")
    configured_path = os.getenv("TRUSTMESH_PROVIDER_DB")
    if not database_url and not configured_path:
        return None
    if card_digest != CARD or not token:
        raise ValueError("purchase routes require the anchored card and buyer authentication")
    if database_url:
        if not database_url.startswith(("postgres://", "postgresql://")):
            raise ValueError("provider database URL must use PostgreSQL")
        return PurchaseAPI(PostgresProviderStore(database_url))
    path = Path(configured_path)
    if not path.is_absolute() or not path.parent.is_dir():
        raise ValueError("provider SQLite requires an absolute state path")
    return PurchaseAPI(Store(path))
