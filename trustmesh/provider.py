import base64
import hashlib
import json
import os
import re
from pathlib import Path
from secrets import compare_digest
from typing import Callable
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import HttpUrl
from starlette.concurrency import run_in_threadpool

from .contracts import Intent, NETWORK, SERVICE
from .identity import (
    BADGE_EXTENSION, CIS8_INDEX, DISCOVERY_ORIGIN, MAX_RESPONSE_BYTES, REGISTRY_INDEX, RPC_PATH,
    IdentityPin, badge_for, clean_https, require_card_binding,
)
from .concordium_settlement import ConcordiumSettlementNode
from .judge_checkout import configured_checkout
from .provider_settlement import Confirmation, ProviderSettlement
from .purchase_api import PAYER, PurchaseAPI, configured_purchases
from .provider_store import PostgresProviderStore
from .x402 import _unique_object

WELL_KNOWN = "/.well-known/agent-card.json"
PROBE_MESSAGE = f"Describe skill {SERVICE}"


def render_card(pin: IdentityPin) -> bytes:
    if not clean_https(pin.provider_origin) or pin.provider_origin.path != "/":
        raise ValueError("configure the exact HTTPS provider origin")
    host = str(pin.provider_origin).rstrip("/")
    badge = badge_for(pin.token_id)
    registry = f"{NETWORK}:{REGISTRY_INDEX}.0"
    value = {
        "type": "https://eips.ethereum.org/EIPS/eip-8004#registration-v1",
        "name": "TrustMesh Nairobi Market Location",
        "description": "Describes a synthetic Westlands cafe location report skill.",
        "version": "1.0.0",
        "supportedInterfaces": [{"url": host + RPC_PATH, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": False, "pushNotifications": False, "extensions": [{
            "uri": BADGE_EXTENSION,
            "description": "Verified by Concordium badge",
            "required": False,
            "params": {
                "tokenAddress": f"{NETWORK}/cis-2:{badge}",
                "owner": {"account": f"{NETWORK}:{pin.owner}"},
                "contracts": {"cis8004": registry, "cis8": f"{NETWORK}:{CIS8_INDEX}.0"},
                "verify": "Check the finalized Concordium Testnet record and the exact Agent Card digest.",
                "verification": {
                    "service": "Concordium Agent Registry",
                    "verifyUrl": f"{DISCOVERY_ORIGIN}/v1/badge-check/{badge}?network=testnet",
                    "mcp": f"{DISCOVERY_ORIGIN}/mcp",
                    "docs": "https://docs.concordium.com/en/mainnet/technical-reference/agent-registry/concordium-badge.html",
                },
            },
        }]},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "skills": [{"id": SERVICE, "name": "Nairobi market location report",
                    "description": "Describes the scope of the synthetic Westlands cafe report.",
                    "tags": ["westlands", "location-analysis"]}],
        "services": [{"name": "A2A", "endpoint": host + WELL_KNOWN, "version": "1.0"}],
        "active": True,
        "x402Support": False,
        "registrations": [{"agentId": pin.token_id, "agentRegistry": registry}],
    }
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    require_card_binding(raw, pin, HttpUrl(host + RPC_PATH))
    return raw


def read_card_file(cards: Path, digest: str) -> bytes:
    if re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        raise FileNotFoundError("Invalid Agent Card release identifier")
    with (cards / f"{digest}.json").open("rb") as handle:
        return handle.read(MAX_RESPONSE_BYTES + 1)


def create_app(
    cards: Path, current_digest: str | None, token: str | None, purchases: PurchaseAPI | None = None,
    settlement: ProviderSettlement | None = None, confirmation_token: str | None = None,
    check_paid_readiness: Callable[[], None] | None = None,
) -> FastAPI:
    app = FastAPI(title="TrustMesh provider", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": "provider"}

    @app.get("/cards/{digest}.json")
    def versioned_card(digest: str) -> Response:
        try:
            raw = read_card_file(cards, digest)
        except OSError:
            raise HTTPException(status_code=404) from None
        if len(raw) > MAX_RESPONSE_BYTES or hashlib.sha256(raw).hexdigest() != digest:
            raise HTTPException(status_code=503)
        return Response(raw, media_type="application/json", headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get(WELL_KNOWN)
    def current_card() -> Response:
        response = versioned_card(current_digest or "")
        response.headers["Cache-Control"] = "no-cache"
        return response

    def require_token(request: Request, expected: str | None) -> None:
        supplied = request.headers.get("Authorization", "").encode("utf-8")
        if not expected or not compare_digest(supplied, f"Bearer {expected}".encode("utf-8")):
            raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Bearer"})

    @app.get("/ready")
    def ready(request: Request) -> dict[str, str]:
        require_token(request, token)
        if check_paid_readiness is None:
            raise HTTPException(status_code=503, detail="Settlement unavailable")
        try:
            check_paid_readiness()
        except RuntimeError:
            raise HTTPException(status_code=503, detail="Settlement unavailable") from None
        return {"status": "ready", "mode": "provider"}

    if purchases is not None:
        @app.get("/v1/purchases/{purchase_id}/report")
        def report(purchase_id: UUID, request: Request) -> Response:
            require_token(request, token)
            signatures = request.headers.getlist("payment-signature")
            if signatures and settlement is None:
                raise HTTPException(status_code=503, detail="Settlement unavailable")
            if len(signatures) > 1:
                raise HTTPException(status_code=400, detail="Expected one payment signature")
            if settlement is not None:
                if signatures:
                    fingerprint = settlement.reserve(purchase_id, signatures[0])
                delivery = settlement.delivery(purchase_id)
                if delivery is not None:
                    response = {"success": True, "network": NETWORK, "payer": PAYER,
                                "transaction": delivery.transaction}
                    return JSONResponse(delivery.model_dump(mode="json"), headers={
                        "Cache-Control": "no-store",
                        "PAYMENT-RESPONSE": base64.b64encode(json.dumps(response).encode()).decode(),
                    })
                if signatures:
                    return JSONResponse({"payload_sha256": fingerprint}, status_code=202,
                                        headers={"Cache-Control": "no-store"})
            response = purchases.challenge(purchase_id)
            if settlement is not None:
                response.headers["TrustMesh-Settlement"] = "owner-local-v1"
            return response

    if settlement is not None and confirmation_token:
        @app.post("/v1/purchases/{purchase_id}/confirmation")
        async def confirm(purchase_id: UUID, request: Request) -> Response:
            require_token(request, confirmation_token)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 4096:
                    raise HTTPException(status_code=413)
                raw.extend(chunk)
            try:
                proof = Confirmation.model_validate_json(json.dumps(json.loads(raw, object_pairs_hook=_unique_object)))
            except (ValueError, RecursionError):
                raise HTTPException(status_code=400, detail="Malformed confirmation") from None
            await run_in_threadpool(settlement.confirm, purchase_id, proof)
            return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post(RPC_PATH)
    async def rpc(request: Request):
        require_token(request, token)
        if request.headers.get("A2A-Version", "1.0") != "1.0":
            raise HTTPException(status_code=400, detail="Supported A2A version is 1.0")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise HTTPException(status_code=413)
            body.extend(chunk)
        try:
            value = json.loads(body, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return rpc_error(None, -32700, "Parse error")
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or type(value.get("id")) not in (str, int):
            return rpc_error(None, -32600, "Invalid request")
        request_id = value["id"]
        if value.get("method") != "SendMessage":
            return rpc_error(request_id, -32601, "Method not found")
        try:
            message = value["params"]["message"]
            valid = (
                message["role"] == "ROLE_USER" and isinstance(message["messageId"], str)
                and 0 < len(message["messageId"]) <= 100
                and isinstance(message["parts"], list) and len(message["parts"]) == 1
            )
        except (KeyError, TypeError):
            valid = False
        if not valid:
            return rpc_error(request_id, -32602, "Expected one Westlands skill request")
        parts = message["parts"]
        context_id = str(uuid4())
        if parts == [{"text": PROBE_MESSAGE}]:
            answer = {"text": "The Nairobi market location skill covers one synthetic Westlands cafe location report."}
        else:
            try:
                part = parts[0]
                if (
                    purchases is None or set(message) != {"role", "messageId", "parts"}
                    or not isinstance(part, dict) or set(part) != {"data"}
                    or not isinstance(part["data"], dict) or set(part["data"]) != {"kind", "intent"}
                    or part["data"]["kind"] != "trustmesh.request_quote.v1"
                ):
                    raise ValueError("invalid request")
                intent = Intent.model_validate_json(json.dumps(part["data"]["intent"]))
                offer = await run_in_threadpool(purchases.quote, intent)
            except (ValueError, TypeError, KeyError):
                return rpc_error(request_id, -32602, "Quote request rejected")
            context_id = str(intent.purchase_id)
            answer = {"data": offer.model_dump(mode="json")}
        return {"jsonrpc": "2.0", "id": request_id, "result": {"message": {
            "messageId": str(uuid4()), "contextId": context_id, "role": "ROLE_AGENT", "parts": [answer],
        }}}

    return app


def rpc_error(request_id: str | int | None, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def configured_app() -> FastAPI:
    digest = os.environ.get("TRUSTMESH_CARD_DIGEST")
    token = os.environ.get("TRUSTMESH_PROVIDER_TOKEN")
    purchases = configured_purchases(digest, token)
    confirmation = os.environ.get("TRUSTMESH_CONFIRMATION_TOKEN")
    settlement = None
    check_paid_readiness = None
    if confirmation:
        if (purchases is None or not isinstance(purchases.store, PostgresProviderStore)
                or confirmation == token or len(confirmation) < 32):
            raise ValueError("hosted settlement requires PostgreSQL and a distinct confirmation secret")
        node = ConcordiumSettlementNode()
        node.require_network()
        settlement = ProviderSettlement(purchases, node.read)

        def check_paid_readiness() -> None:
            purchases.store.require_available()
            node.require_network()
    cards = Path(os.environ.get("TRUSTMESH_CARD_DIRECTORY", "cards"))
    app = create_app(cards, digest, token, purchases, settlement, confirmation, check_paid_readiness)
    checkout = configured_checkout(purchases.store if purchases else None, lambda digest: read_card_file(cards, digest))
    if checkout is not None:
        app.include_router(checkout)
    return app


def main() -> None:
    from argparse import ArgumentParser

    parser = ArgumentParser(description="Create a content-addressed, post-registration Agent Card")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--token-id", required=True, type=int)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--directory", type=Path, default=Path("cards"))
    args = parser.parse_args()
    pin = IdentityPin(token_id=args.token_id, provider_origin=HttpUrl(args.origin),
                      owner=args.owner, recipient=args.recipient)
    raw = render_card(pin)
    digest = hashlib.sha256(raw).hexdigest()
    args.directory.mkdir(parents=True, exist_ok=True)
    path = args.directory / f"{digest}.json"
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("existing card differs from the release digest")
    else:
        with path.open("xb") as handle:
            handle.write(raw)
    print(f"badge={badge_for(pin.token_id)}\nsha256={digest}\nfile={path}")


if __name__ == "__main__":
    main()
else:
    # Render generates the card before exporting its digest and importing the ASGI app.
    app = configured_app()
