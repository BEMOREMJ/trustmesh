import json
import subprocess
from io import BytesIO
from pathlib import Path
from time import monotonic

from pydantic import HttpUrl

from .contracts import NETWORK, IdentityRejected
from .identity import (
    REGISTRY_INDEX, REGISTRY_SUBINDEX, ConcordiumDiscovery, FinalizedAgent, IdentityPin, IdentityUnavailable, badge_for,
    base58check,
)

TESTNET_GENESIS = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796"
DEFAULT_NODE = "grpc.testnet.concordium.com:20000"
NODE_READER = Path(__file__).resolve().parent.parent / "contracts" / "registry-read.mjs"
TEMPORARY_READER_FAILURE = 75


def decode_agent_view(raw: bytes, finalized_block: str) -> FinalizedAgent:
    """Decode the standard and deployed Testnet AgentView formats."""
    stream = BytesIO(raw)

    def read(count: int) -> bytes:
        if count > len(raw) - stream.tell():
            raise ValueError("truncated AgentView")
        return stream.read(count)

    def number(count: int) -> int:
        return int.from_bytes(read(count), "little")

    def option() -> bool:
        marker = number(1)
        if marker not in (0, 1):
            raise ValueError("invalid AgentView option")
        return bool(marker)

    def string() -> str:
        return read(number(4)).decode("utf-8")

    def account() -> str:
        return base58check(b"\x01" + read(32))

    first_byte = number(1)
    # Public Testnet responses prefix a present view with 1 and append metadata.
    wrapped_testnet_view = first_byte == 1
    token_length = number(1) if wrapped_testnet_view else first_byte
    if token_length != 8:
        raise ValueError("invalid AgentView token length")
    token = number(8)
    owner = account()
    uri = HttpUrl(string()) if option() else None
    digest = read(32).hex() if option() else None
    if option():
        raise ValueError("TrustMesh requires a native-only Registry entry")
    recipient = account() if option() else None
    status_tag = number(1)
    if status_tag not in (0, 1):
        raise ValueError("invalid AgentView status")
    read(8)  # Registration timestamp.
    if option():
        read(8)  # Revocation timestamp.
    if option():
        string()  # Revocation reason.
    if wrapped_testnet_view:
        for _ in range(number(4)):
            string()  # Metadata key.
            read(number(4))  # Metadata value.
    if stream.read(1):
        raise ValueError("unexpected data after AgentView")

    return FinalizedAgent(
        network=NETWORK, registry_index=REGISTRY_INDEX, registry_subindex=REGISTRY_SUBINDEX,
        token_id=token, finalized_block=finalized_block, status="revoked" if status_tag else "active",
        owner=owner, recipient=recipient, card_uri=uri, card_sha256=digest,
    )


def read_finalized_agent(
    token_id: int, endpoint: str = DEFAULT_NODE, *, reader: Path = NODE_READER,
    retry_transient: bool = False,
) -> FinalizedAgent:
    try:
        command = ["node", str(reader), str(token_id), endpoint]
        deadline = monotonic() + 12
        result = subprocess.run(command, capture_output=True, timeout=12)
        remaining = deadline - monotonic()
        if retry_transient and result.returncode == TEMPORARY_READER_FAILURE and remaining >= 1:
            result = subprocess.run(command, capture_output=True, timeout=remaining)
        if result.returncode == TEMPORARY_READER_FAILURE:
            raise IdentityUnavailable("The finalized Testnet Registry is temporarily unavailable. Try again.")
        result.check_returncode()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IdentityUnavailable("The finalized Testnet Registry could not be read. Try again.") from exc
    except subprocess.CalledProcessError as exc:
        raise IdentityRejected("finalized Testnet Registry query failed") from exc
    try:
        proof = json.loads(result.stdout)
        if proof["genesis"] != TESTNET_GENESIS:
            raise ValueError("wrong Testnet genesis")
        return decode_agent_view(bytes.fromhex(proof["agent_view_hex"]), proof["finalized_block"])
    except (TypeError, ValueError, KeyError) as exc:
        raise IdentityRejected("invalid finalized Testnet Registry proof") from exc


def main() -> None:
    from argparse import ArgumentParser
    from functools import partial

    parser = ArgumentParser(description="Check one pinned TrustMesh provider identity")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--token-id", required=True, type=int)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--node", default=DEFAULT_NODE)
    parser.add_argument("--direct", action="store_true", help="Check the node directly without hosted discovery")
    args = parser.parse_args()
    pin = IdentityPin(token_id=args.token_id, provider_origin=HttpUrl(args.origin),
                      owner=args.owner, recipient=args.recipient)
    discovery = ConcordiumDiscovery(pin, partial(read_finalized_agent, endpoint=args.node))
    try:
        badge = badge_for(pin.token_id) if args.direct else discovery.discover()
        print(discovery.verify(badge).model_dump_json(indent=2))
    except IdentityRejected as exc:
        parser.exit(1, f"Identity rejected. {exc}\n")


if __name__ == "__main__":
    main()
