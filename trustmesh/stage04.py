"""Owner-side, non-spending Stage 04 preflight."""

import argparse
from functools import partial
from getpass import getpass
import json
from pathlib import Path
import time
from typing import Callable
from uuid import UUID, uuid4

import httpx

from .contracts import DiscoveryPort, IdentityRejected, Intent, PaymentRequest, Policy, Provider, Quote, ReportInput, SERVICE, SponsorPolicy
from .identity import ConcordiumDiscovery, IdentityPin, badge_for
from .policy import denial_reason, digest
from .purchase_api import BUYER_CAP, CARD, ORIGIN, PAYER, RECIPIENT, SPONSOR, QuoteOffer
from .registry import NODE_READER, read_finalized_agent
from .workflow import QuoteUnavailable, verified_quote
from .x402 import ChallengeRejected, _unique_object, require_payment_challenge

INPUTS = ReportInput(area="Westlands", category="cafe")
POLICY = Policy(revision="stage04-owner-v1", service=SERVICE, allowed_inputs=INPUTS,
                price_cap_microccd=BUYER_CAP, asset="CCD", approval="required")


class PinnedDiscovery(ConcordiumDiscovery):
    def verify(self, badge: str) -> Provider:
        provider = super().verify(badge)
        if provider.card_sha256 != CARD:
            raise IdentityRejected("anchored card release changed")
        return provider


class DirectPinnedDiscovery(PinnedDiscovery):
    def discover(self) -> str:
        return badge_for(self.pin.token_id)


class ProviderHTTP:
    def __init__(self, client: httpx.Client, token: str):
        self.client = client
        self.token = token
        self.headers = {"Authorization": f"Bearer {token}", "A2A-Version": "1.0", "Accept-Encoding": "identity"}
        self.request_id: str | None = None
        self.can_confirm = False

    def request_quote(self, provider: Provider, intent: Intent, now: int) -> Quote:
        request_id = str(uuid4())
        message = {"role": "ROLE_USER", "messageId": str(uuid4()), "parts": [{"data": {
            "kind": "trustmesh.request_quote.v1", "intent": intent.model_dump(mode="json"),
        }}]}
        try:
            with self.client.stream(
                "POST", str(provider.a2a_url), headers=self.headers, follow_redirects=False,
                json={"jsonrpc": "2.0", "id": request_id, "method": "SendMessage", "params": {"message": message}},
            ) as response:
                if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ValueError("unexpected A2A HTTP response")
                body = bytearray()
                for chunk in response.iter_raw():
                    body.extend(chunk)
                    if len(body) > 16_384:
                        raise ValueError("A2A response too large")
            payload = json.loads(body, object_pairs_hook=_unique_object)
            if set(payload) != {"jsonrpc", "id", "result"} or payload["jsonrpc"] != "2.0" or payload["id"] != request_id:
                raise ValueError("JSON-RPC response mismatch")
            reply = payload["result"]["message"]
            part, = reply["parts"]
            if reply["role"] != "ROLE_AGENT" or reply["contextId"] != str(intent.purchase_id) or set(part) != {"data"}:
                raise ValueError("unexpected A2A message")
            if set(part["data"]) != set(QuoteOffer.model_fields):
                raise ValueError("quote envelope is incomplete")
            offer = QuoteOffer.model_validate_json(json.dumps(part["data"]))
            if offer.card_sha256 != provider.card_sha256:
                raise ValueError("quote card mismatch")
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError, AttributeError):
            raise QuoteUnavailable("authenticated A2A quote did not validate") from None
        self.request_id = request_id
        return offer.quote

    def unpaid(self, url: str) -> tuple[int, str]:
        try:
            with self.client.stream("GET", url, headers=self.headers, follow_redirects=False) as response:
                values = response.headers.get_list("payment-required")
                self.can_confirm = response.headers.get("trustmesh-settlement") == "owner-local-v1"
                return response.status_code, values[0] if len(values) == 1 else ""
        except httpx.HTTPError:
            raise ChallengeRejected("report resource unavailable") from None


def inspect_challenge(
    discovery: DiscoveryPort, provider_http: ProviderHTTP, intent: Intent,
    sponsor: SponsorPolicy, clock: Callable[[], int],
) -> tuple[PaymentRequest, Provider, int, str, dict]:
    provider, quote = verified_quote(discovery, provider_http, intent, clock)
    reason = denial_reason(intent, provider, POLICY, quote, sponsor, None, clock())
    if reason != "approval_required":
        raise ChallengeRejected(reason or "owner approval must be required")
    status, header = provider_http.unpaid(str(quote.resource))
    current = discovery.verify(provider.badge)
    preview = PaymentRequest(
        attempt_id=intent.purchase_id, quote=quote, quote_sha256=digest(quote),
        policy_revision=POLICY.revision, buyer_cap_microccd=BUYER_CAP, provider=provider,
        expected_payer=PAYER, sponsor_policy=sponsor, expires_at=quote.expiry,
    )
    terms = require_payment_challenge(preview, current, clock(), status, header)
    return preview, current, status, header, terms


def preflight(
    discovery: DiscoveryPort, provider_http: ProviderHTTP, intent: Intent,
    sponsor: SponsorPolicy, clock: Callable[[], int],
) -> dict:
    preview, current, status, _, terms = inspect_challenge(discovery, provider_http, intent, sponsor, clock)
    provider, quote = preview.provider, preview.quote
    return {
        "purchase_id": str(intent.purchase_id), "request_id": provider_http.request_id,
        "quote_id": str(quote.quote_id), "quote_sha256": digest(quote), "quote_expiry": quote.expiry,
        "badge": provider.badge, "quote_identity_block": provider.finalized_block,
        "challenge_identity_block": current.finalized_block, "card_sha256": current.card_sha256,
        "resource": str(quote.resource), "http_status": status, "terms": terms,
        "buyer": PAYER, "buyer_cap_microccd": BUYER_CAP, "policy": "approval_required",
        "settlement_ready": provider_http.can_confirm, "submitted": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Check the hosted TrustMesh purchase without authorizing payment")
    parser.add_argument("--registry-reader", type=Path, default=NODE_READER)
    parser.add_argument("--purchase-id", type=UUID, default=None)
    parser.add_argument("--verify-revoked", action="store_true")
    parser.add_argument("--direct", action="store_true",
                        help="Select the pinned provider directly and verify it against finalized Testnet state")
    args = parser.parse_args()
    reader = partial(read_finalized_agent, reader=args.registry_reader)
    if args.verify_revoked:
        try:
            record = reader(44)
        except IdentityRejected as exc:
            parser.exit(1, f"Stage 04 revoked check unavailable. {exc}\n")
        if record.status != "revoked":
            parser.exit(1, "Stage 04 token 44 did not return revoked status.\n")
        print(json.dumps({"token": 44, "network": record.network, "status": record.status,
                          "finalized_block": record.finalized_block, "submitted": False}))
        return
    discovery_type = DirectPinnedDiscovery if args.direct else PinnedDiscovery
    discovery = discovery_type(IdentityPin(token_id=1980, provider_origin=ORIGIN,
                                           owner=RECIPIENT, recipient=RECIPIENT), reader)
    intent = Intent(purchase_id=args.purchase_id or uuid4(), buyer=PAYER, service=SERVICE, inputs=INPUTS)
    # Preflight uses a placeholder fee cap because it performs no signing or fee estimate.
    sponsor = SponsorPolicy(revision="stage04-preview", sponsor=SPONSOR, max_fee_microccd=1)
    try:
        with httpx.Client(trust_env=False, timeout=8) as client:
            output = preflight(discovery, ProviderHTTP(client, getpass("Existing provider token: ")),
                               intent, sponsor, lambda: int(time.time()))
            output["discovery_mode"] = "pinned_direct" if args.direct else "mcp_rest"
            print(json.dumps(output, indent=2))
    except (IdentityRejected, QuoteUnavailable, ChallengeRejected) as exc:
        parser.exit(1, f"Stage 04 preflight stopped. {exc}\n")


if __name__ == "__main__":
    main()
