"""Owner-run policy check for the bounded Stage 03 loopback runner."""

import base64
import json
import os
from functools import partial
from pathlib import Path
import sys
import time
from uuid import UUID, uuid5

from pydantic import HttpUrl

from .contracts import Approval, Intent, PaymentRequest, Policy, Quote, ReportInput, SERVICE, SponsorPolicy
from .identity import ConcordiumDiscovery, IdentityPin, badge_for
from .policy import denial_reason, digest
from .registry import read_finalized_agent
from .x402 import require_payment_challenge

ORIGIN = HttpUrl("https://trustmesh-provider-testnet.onrender.com/")
RECIPIENT = "3J3EkuncTnNJeFZzcyCvuPZhS2QH1dCvDpA3b3P5Su381Eay9Y"
CARD = "c5169aef8060bbe50eaf36fdbcabae2f99057dcf8e124102e7037e1494c1626d"


def main() -> None:
    data = json.load(sys.stdin)
    pin = IdentityPin(token_id=1980, provider_origin=ORIGIN, owner=RECIPIENT, recipient=RECIPIENT)
    reader = Path(os.environ["TRUSTMESH_REGISTRY_READER"])
    discovery = ConcordiumDiscovery(pin, partial(read_finalized_agent, reader=reader))
    provider = discovery.verify(badge_for(pin.token_id))
    if provider.card_sha256 != CARD:
        raise ValueError("provider card changed")
    now = int(time.time())
    expiry = data["expiresAt"]
    purchase_id = UUID(data["purchaseId"])
    inputs = ReportInput(area="Westlands", category="cafe")
    intent = Intent(purchase_id=purchase_id, buyer=data["buyer"], service=SERVICE, inputs=inputs)
    policy = Policy(
        revision="stage03-owner-v1", service=SERVICE, allowed_inputs=inputs,
        price_cap_microccd=150_000, asset="CCD", approval="required",
    )
    sponsor = SponsorPolicy(
        revision="stage03-fee-v1", sponsor=data["sponsor"], max_fee_microccd=data["feeLimit"],
    )
    resource = f"{ORIGIN}v1/purchases/{purchase_id}/report"
    quote = Quote(
        quote_id=uuid5(purchase_id, "stage03-westlands-quote"), intent=intent, badge=provider.badge,
        origin=ORIGIN, resource=HttpUrl(resource), network=provider.network, protocol_version=2,
        scheme="exact", payment_flow="upfront", asset="CCD", price_microccd=100_000,
        recipient=RECIPIENT, sponsor=sponsor.sponsor, expiry=expiry,
    )
    quote_digest = digest(quote)
    # The caller is the local owner session, after its purchase-specific approval prompt.
    approval = Approval(
        approval_id=uuid5(purchase_id, "owner-approval"), policy_revision=policy.revision,
        quote_sha256=quote_digest, expires_at=expiry,
    )
    reason = denial_reason(intent, provider, policy, quote, sponsor, approval, now)
    if reason:
        raise ValueError(reason)
    request = PaymentRequest(
        attempt_id=purchase_id, quote=quote, quote_sha256=quote_digest,
        policy_revision=policy.revision, buyer_cap_microccd=policy.price_cap_microccd,
        provider=provider, expected_payer=intent.buyer, sponsor_policy=sponsor, expires_at=expiry,
    )
    challenge = data["challenge"]
    # The fixture uses loopback transport. Match the actual fixture URL before mapping its
    # resource to the verified provider's product URL for the shared TrustMesh policy check.
    fixture_url = HttpUrl(data["fixtureUrl"])
    if (
        fixture_url.scheme != "http" or fixture_url.host != "127.0.0.1"
        or str(fixture_url) != challenge["resource"]["url"]
        or fixture_url.path != quote.resource.path
        or any((fixture_url.username, fixture_url.password, fixture_url.query, fixture_url.fragment))
    ):
        raise ValueError("loopback resource mismatch")
    challenge["resource"]["url"] = resource
    header = base64.b64encode(json.dumps(challenge).encode()).decode()
    require_payment_challenge(request, provider, now, 402, header)
    print(json.dumps({
        "quoteId": str(quote.quote_id), "quoteSha256": quote_digest,
        "approvalId": str(approval.approval_id), "providerBlock": provider.finalized_block,
        "providerBadge": provider.badge, "cardSha256": provider.card_sha256, "resource": resource,
    }))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Stage 03 policy rejected: {exc}")
