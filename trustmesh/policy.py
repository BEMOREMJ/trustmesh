import hashlib

from .contracts import Approval, HttpUrl, Intent, Policy, Provider, Quote, Record, SponsorPolicy


def digest(record: Record) -> str:
    # Version 1 uses Pydantic field order and compact UTF-8 JSON.
    # Live interoperability carries this digest verbatim with the validated quote.
    return hashlib.sha256(record.model_dump_json().encode("utf-8")).hexdigest()


def origin(url: HttpUrl) -> str:
    return f"{url.scheme}://{url.host}:{url.port}"


def verify_provider(provider: Provider, badge: str) -> bool:
    return (
        provider.badge == badge
        and provider.status == "active"
        and provider.origin.scheme == "https"
        and provider.origin.port == 443
        and provider.origin.path == "/"
        and provider.a2a_url.path == "/rpc"
        and origin(provider.a2a_url) == origin(provider.origin)
        and all(
            part is None
            for url in (provider.origin, provider.a2a_url)
            for part in (url.username, url.password, url.query, url.fragment)
        )
    )


def same_provider(previous: Provider, current: Provider) -> bool:
    return previous.model_dump(exclude={"finalized_block"}) == current.model_dump(
        exclude={"finalized_block"}
    )


def denial_reason(
    intent: Intent,
    provider: Provider,
    policy: Policy,
    quote: Quote,
    sponsor: SponsorPolicy,
    approval: Approval | None,
    now: int,
) -> str | None:
    if policy.service != intent.service or policy.allowed_inputs != intent.inputs:
        return "scope_denied"
    if (
        quote.intent != intent
        or quote.badge != provider.badge
        or quote.origin != provider.origin
        or quote.network != provider.network
        or quote.recipient != provider.recipient
        or quote.asset != policy.asset
        or quote.sponsor != sponsor.sponsor
        or str(quote.resource) != f"{provider.origin}v1/purchases/{intent.purchase_id}/report"
    ):
        return "quote_binding_mismatch"
    if not now < quote.expiry <= now + 120:
        return "quote_expiry_invalid"
    if quote.price_microccd > policy.price_cap_microccd:
        return "over_budget"
    if policy.approval == "required" and (
        approval is None
        or approval.quote_sha256 != digest(quote)
        or approval.policy_revision != policy.revision
        or not now < approval.expires_at <= quote.expiry
    ):
        return "approval_required"
    return None
