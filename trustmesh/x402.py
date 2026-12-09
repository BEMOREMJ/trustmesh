"""Check the unsigned x402 challenge before handing control to the local signer."""

import base64
import binascii
import json
from typing import Callable

from .contracts import DiscoveryPort, IdentityRejected, PaymentNotSubmitted, PaymentRequest, Provider, Receipt
from .policy import digest, same_provider, verify_provider


class ChallengeRejected(PaymentNotSubmitted):
    """The resource did not offer the authorized terms."""


def require_payment_challenge(
    request: PaymentRequest, current_provider: Provider, now: int,
    status: int, payment_required: str,
) -> dict:
    """Return the one matching offer. The caller must use a fresh finalized provider read."""
    quote = request.quote
    if not verify_provider(current_provider, quote.badge) or not same_provider(
        request.provider, current_provider
    ):
        raise ChallengeRejected("provider_changed")
    expected_resource = f"{current_provider.origin}v1/purchases/{quote.intent.purchase_id}/report"
    if (
        quote.origin != current_provider.origin
        or str(quote.resource) != expected_resource
        or quote.recipient != current_provider.recipient
        or quote.network != current_provider.network
        or request.quote_sha256 != digest(quote)
        or quote.sponsor != request.sponsor_policy.sponsor
    ):
        raise ChallengeRejected("authorization_mismatch")
    if quote.price_microccd > request.buyer_cap_microccd:
        raise ChallengeRejected("over_budget")
    remaining = min(quote.expiry, request.expires_at) - now
    if remaining <= 0:
        raise ChallengeRejected("expired")
    if status != 402 or not payment_required or len(payment_required) > 16_384:
        raise ChallengeRejected("missing_payment_challenge")
    try:
        challenge = json.loads(
            base64.b64decode(payment_required, validate=True).decode("utf-8"),
            object_pairs_hook=_unique_object,
        )
    except (binascii.Error, ValueError, RecursionError):
        raise ChallengeRejected("invalid_payment_challenge") from None
    if (
        not isinstance(challenge, dict)
        or type(challenge.get("x402Version")) is not int
        or challenge["x402Version"] != quote.protocol_version
        or not isinstance(challenge.get("resource"), dict)
        or challenge["resource"].get("url") != expected_resource
        or not isinstance(challenge.get("accepts"), list)
    ):
        raise ChallengeRejected("resource_or_protocol_mismatch")

    expected = {
        "scheme": quote.scheme, "network": quote.network, "asset": quote.asset,
        "amount": str(quote.price_microccd), "payTo": quote.recipient,
    }
    extra = {"feePayer": quote.sponsor, "paymentFlow": quote.payment_flow}
    matching = [
        offer for offer in challenge["accepts"]
        if isinstance(offer, dict)
        and all(offer.get(key) == value for key, value in expected.items())
        and offer.get("extra") == extra
        and type(offer.get("maxTimeoutSeconds")) is int
        and 0 < offer["maxTimeoutSeconds"] <= remaining
    ]
    if len(matching) != 1:
        raise ChallengeRejected("payment_terms_mismatch")
    return matching[0]


def _unique_object(pairs: list[tuple]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("repeated JSON member")
        value[key] = item
    return value


class ChallengeCheckedPayment:
    """Payment port that gates the local signer using the actual unsigned HTTP reply."""

    def __init__(
        self,
        discovery: DiscoveryPort,
        fetch_unpaid: Callable[[str], tuple[int, str]],
        submit_checked: Callable[[PaymentRequest, dict], Receipt],
        reconcile: Callable[[PaymentRequest], Receipt | None],
        clock: Callable[[], int],
    ):
        self._discovery = discovery
        self._fetch_unpaid = fetch_unpaid
        self._submit_checked = submit_checked
        self._reconcile = reconcile
        self._clock = clock

    def submit(self, request: PaymentRequest) -> Receipt:
        status, header = self._fetch_unpaid(str(request.quote.resource))
        try:
            provider = self._discovery.verify(request.quote.badge)
        except IdentityRejected:
            raise ChallengeRejected("provider_changed") from None
        offer = require_payment_challenge(request, provider, self._clock(), status, header)
        return self._submit_checked(request, offer)

    def reconcile(self, request: PaymentRequest) -> Receipt | None:
        return self._reconcile(request)
