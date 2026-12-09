import hashlib
import json
from collections.abc import Callable
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import Field, HttpUrl, ValidationError

from .contracts import NETWORK, SERVICE, Digest, Identifier, IdentityRejected, Network, Provider, Record
from .policy import origin

REGISTRY_INDEX = 12802
REGISTRY_SUBINDEX = 0
CIS8_INDEX = 12801
BADGE_EXTENSION = "https://docs.concordium.com/a2a-extensions/concordium-badge/v1"
DISCOVERY_ORIGIN = "https://agent-registry-mcp.concordium.com"
RPC_PATH = "/rpc"
MAX_RESPONSE_BYTES = 64 * 1024
TokenId = Annotated[int, Field(ge=0, le=2**64 - 1)]


class IdentityPin(Record):
    token_id: TokenId
    provider_origin: HttpUrl
    owner: Identifier
    recipient: Identifier


class FinalizedAgent(Record):
    """Normalized output of a separate node read at one finalized block."""

    network: Network
    registry_index: Literal[12802]
    registry_subindex: Literal[0]
    token_id: TokenId
    finalized_block: Digest
    status: Literal["active", "revoked"]
    owner: Identifier
    recipient: Identifier | None
    card_uri: HttpUrl | None
    card_sha256: Digest | None


class IdentityUnavailable(IdentityRejected):
    """A required identity source could not be reached or read."""


def badge_for(token_id: int) -> str:
    # CIS-2 token address: version, ULEB128(12802), ULEB128(0), and little-endian u64.
    payload = bytes((2, 0x82, 0x64, 0)) + token_id.to_bytes(8, "little")
    return base58check(payload)


def base58check(payload: bytes) -> str:
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    value = int.from_bytes(payload + checksum, "big")
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    digits = []
    while value:
        value, remainder = divmod(value, 58)
        digits.append(alphabet[remainder])
    return "".join(reversed(digits))


def clean_https(url: HttpUrl) -> bool:
    return url.scheme == "https" and url.port == 443 and all(
        part is None for part in (url.username, url.password, url.query, url.fragment)
    )


def card_path(digest: str) -> str:
    return f"/cards/{digest}.json"


def fetch_bytes(url: str, *, params: dict[str, str] | None = None) -> bytes:
    deadline = monotonic() + 5
    try:
        with httpx.stream(
            "GET", url, params=params, timeout=httpx.Timeout(3), follow_redirects=False,
            trust_env=False, headers={"Accept-Encoding": "identity"},
        ) as response:
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise IdentityRejected("unexpected response encoding")
            body = bytearray()
            for chunk in response.iter_raw():
                if monotonic() > deadline or len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise IdentityRejected("identity response limit exceeded")
                body.extend(chunk)
            return bytes(body)
    except httpx.HTTPError as exc:
        raise IdentityRejected("identity endpoint unavailable") from exc


class ConcordiumDiscovery:
    def __init__(
        self, pin: IdentityPin, read_finalized: Callable[[int], FinalizedAgent],
        *, read_card: Callable[[str], bytes] | None = None,
    ):
        if not clean_https(pin.provider_origin) or pin.provider_origin.path != "/":
            raise ValueError("configure the exact HTTPS provider origin")
        self.pin = pin
        self.read_finalized = read_finalized
        self.read_card = read_card

    def discover(self) -> str:
        # Direct hosted badge lookup for the single configured provider. Skip remote card fetching.
        badge = badge_for(self.pin.token_id)
        fetch_bytes(
            f"{DISCOVERY_ORIGIN}/v1/verify-agent-card/{badge}",
            params={"network": "testnet", "fetch": "false"},
        )
        return badge

    def verify(self, badge: str) -> Provider:
        if badge != badge_for(self.pin.token_id):
            raise IdentityRejected("badge does not match the configured Testnet token")
        try:
            agent = self.read_finalized(self.pin.token_id)
        except (OSError, ValidationError) as exc:
            raise IdentityRejected("finalized Registry read unavailable") from exc
        if (
            agent.token_id != self.pin.token_id or agent.status != "active"
            or agent.owner != self.pin.owner or agent.recipient != self.pin.recipient
            or agent.card_uri is None or agent.card_sha256 is None
        ):
            raise IdentityRejected("finalized Registry binding failed")
        if (
            not clean_https(agent.card_uri) or origin(agent.card_uri) != origin(self.pin.provider_origin)
            or agent.card_uri.path != card_path(agent.card_sha256)
        ):
            raise IdentityRejected("anchored card URL is outside its configured origin or release path")
        try:
            card = (self.read_card(agent.card_sha256) if self.read_card is not None
                    else fetch_bytes(str(agent.card_uri)))
        except OSError as exc:
            raise IdentityUnavailable("The provider's anchored Agent Card could not be read.") from exc
        if len(card) > MAX_RESPONSE_BYTES or hashlib.sha256(card).hexdigest() != agent.card_sha256:
            raise IdentityRejected("card digest mismatch")
        rpc_url = HttpUrl(f"{str(self.pin.provider_origin).rstrip('/')}{RPC_PATH}")
        require_card_binding(card, self.pin, rpc_url)
        return Provider(
            badge=badge, network=agent.network, registry_index=agent.registry_index,
            registry_subindex=agent.registry_subindex, status=agent.status, origin=self.pin.provider_origin,
            a2a_url=rpc_url, card_sha256=agent.card_sha256, finalized_block=agent.finalized_block,
            recipient=self.pin.recipient, protocol="1.0", registry_owner=agent.owner, card_uri=agent.card_uri,
        )


def require_card_binding(card: bytes, pin: IdentityPin, rpc_url: HttpUrl) -> None:
    try:
        value = json.loads(card)
        extensions = [e for e in value["capabilities"]["extensions"] if e["uri"] == BADGE_EXTENSION]
        params = extensions[0]["params"] if len(extensions) == 1 else {}
        registry = f"{NETWORK}:{REGISTRY_INDEX}.{REGISTRY_SUBINDEX}"
        if (
            value["active"] is not True
            or params.get("tokenAddress") != f"{NETWORK}/cis-2:{badge_for(pin.token_id)}"
            or params["owner"]["account"] != f"{NETWORK}:{pin.owner}"
            or params["contracts"]["cis8004"] != registry
            or params["contracts"]["cis8"] != f"{NETWORK}:{CIS8_INDEX}.0"
            or not any(type(r["agentId"]) is int and r["agentId"] == pin.token_id
                       and r["agentRegistry"] == registry for r in value["registrations"])
            or not any(i["protocolBinding"] == "JSONRPC" and i["protocolVersion"] == "1.0"
                       and HttpUrl(i["url"]) == rpc_url for i in value["supportedInterfaces"])
            or not any(s["id"] == SERVICE for s in value["skills"])
        ):
            raise IdentityRejected("Agent Card does not match the configured provider")
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise IdentityRejected("invalid Agent Card") from exc
