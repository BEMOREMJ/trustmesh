"""Owner-operated signing and recovery for the Stage 04 purchase."""

import argparse
import base64
from functools import partial
from getpass import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID, uuid4

import httpx

from .concordium_settlement import ConcordiumSettlementNode, NODE_READER as PAYMENT_READER
from .contracts import Approval, IdentityRejected, Intent, PaymentRequest, Quote, Receipt, Report, SERVICE, SponsorPolicy
from .identity import IdentityPin
from .policy import denial_reason, digest
from .provider_settlement import Confirmation, Delivery
from .purchase_api import ORIGIN, PAYER, PRICE, RECIPIENT, SPONSOR
from .registry import NODE_READER, read_finalized_agent
from .stage04 import DirectPinnedDiscovery, INPUTS, POLICY, PinnedDiscovery, ProviderHTTP, inspect_challenge
from .store import Store
from .workflow import DeliveryUnavailable, QuoteUnavailable, Workflow, verified_quote
from .x402 import ChallengeCheckedPayment, ChallengeRejected


class LocalBridge:
    def __init__(self, http: ProviderHTTP, journal: Path, confirmation_token: str, keys: dict[str, str]):
        self.http = http
        self.journal = journal
        self.confirmation_token = confirmation_token
        self.keys = keys
        self.challenge_header = ""
        self.node = ConcordiumSettlementNode()

    def unpaid(self, url: str) -> tuple[int, str]:
        status, self.challenge_header = self.http.unpaid(url)
        if not self.http.can_confirm:
            raise ChallengeRejected("settlement is not enabled at the verified origin")
        return status, self.challenge_header

    def submit_checked(self, request: PaymentRequest, offer: dict) -> Receipt:
        source = PAYMENT_READER.with_name("stage04.mjs")
        env = {**os.environ, **self.keys, "TRUSTMESH_PROVIDER_TOKEN": self.http.token}
        env.pop("TRUSTMESH_CONFIRMATION_TOKEN", None)
        try:
            completed = subprocess.run(
                ["node", str(source)], input=json.dumps({
                    "journal": str(self.journal), "request": request.model_dump(mode="json"),
                    "header": self.challenge_header, "a2aRequestId": self.http.request_id,
                }), text=True, capture_output=True, timeout=115, env=env,
            )
            if completed.returncode != 0:
                raise TimeoutError("payment process stopped")
        except (OSError, subprocess.SubprocessError):
            raise TimeoutError("payment process unavailable") from None
        finally:
            self.keys.clear()
        receipt = self.reconcile(request)
        if receipt is None:
            raise TimeoutError("payment finality unresolved")
        return receipt

    def evidence(self) -> dict:
        try:
            events = self.journal.read_text(encoding="utf8").splitlines()
        except FileNotFoundError:
            return {}
        # A partial final line may be left by a terminated process. Earlier durable events survive.
        records = {}
        for line in events:
            try:
                record = json.loads(line)
                records[record["event"]] = record
            except (ValueError, KeyError, TypeError):
                break
        return records

    def reconcile(self, request: PaymentRequest) -> Receipt | None:
        events = self.evidence()
        attempt = events.get("attempt_opened", {})
        if attempt.get("attemptId") != str(request.attempt_id) or attempt.get("quoteSha256") != request.quote_sha256:
            return None
        submission = events.get("node_submission_accepted") or events.get("submission_candidate")
        if not submission or submission.get("purchaseId") != str(request.quote.intent.purchase_id):
            return None
        return self.node.finalized_receipt(request, submission["hash"])

    def retrieve(self, quote: Quote, receipt: Receipt) -> Report:
        url = str(quote.resource)
        fingerprint = self.evidence().get("provider_payload_reserved", {}).get("payloadSha256")
        if not fingerprint:
            raise DeliveryUnavailable("no recorded provider payload binding")
        confirmation = Confirmation(payload_sha256=fingerprint, receipt=receipt)
        try:
            confirmed = self.http.client.post(
                url.removesuffix("/report") + "/confirmation",
                headers={"Authorization": f"Bearer {self.confirmation_token}"},
                content=confirmation.model_dump_json(), follow_redirects=False, timeout=20,
            )
            if confirmed.status_code != 204:
                raise DeliveryUnavailable("hosted confirmation unavailable")
            response = self.http.client.get(url, headers=self.http.headers, follow_redirects=False)
            if response.status_code != 200 or len(response.content) > 16_384:
                raise DeliveryUnavailable("paid report unavailable")
            paid = json.loads(base64.b64decode(response.headers["payment-response"], validate=True))
            delivery = Delivery.model_validate_json(response.content)
            if (
                paid.get("success") is not True or paid.get("network") != quote.network
                or paid.get("payer") != PAYER or paid.get("transaction") != receipt.tx_hash
                or delivery.transaction != receipt.tx_hash or delivery.quote_id != quote.quote_id
                or delivery.report_sha256 != digest(delivery.report)
            ):
                raise DeliveryUnavailable("paid report binding mismatch")
            return delivery.report
        except (ValueError, KeyError, AttributeError, httpx.HTTPError):
            raise DeliveryUnavailable("paid report could not be verified") from None


def fee_preview(max_fee: int) -> dict:
    command = ["node", str(PAYMENT_READER.with_name("preflight.mjs")), PAYER, SPONSOR, str(max_fee)]
    for attempt in range(3):
        if attempt:
            time.sleep(attempt)
        try:
            result = subprocess.run(command, text=True, capture_output=True, timeout=22)
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise SystemExit("Read-only fee preflight timed out before signing.") from None
            continue
        except OSError:
            raise SystemExit("Could not start the read-only fee preflight.") from None
        if result.returncode != 75 or attempt == 2:
            break
    try:
        report = json.loads(result.stdout)
    except ValueError:
        detail = next((line for line in result.stderr.splitlines()
                       if line.startswith("Read-only preflight failed: ")), None)
        raise SystemExit(detail or "Read-only fee preflight returned no estimate.") from None
    if not isinstance(report, dict):
        raise SystemExit("Read-only fee preflight returned an invalid estimate.")
    if report.get("underFeeLimit") is False:
        raise SystemExit("Read-only fee estimate exceeded the approved cap.")
    if report.get("balancesCoverEstimate") is False:
        raise SystemExit("Read-only fee preflight found insufficient funds.")
    if result.returncode or report.get("underFeeLimit") is not True or report.get("balancesCoverEstimate") is not True:
        raise SystemExit("Read-only fee preflight did not verify the approved limits.")
    return report


def diagnose(discovery, intent: Intent, max_fee: int, clock) -> None:
    fee_preview(max_fee)
    token = getpass("Provider bearer token: ")
    if not token:
        raise SystemExit("The hosted quote check requires a provider bearer token.")
    keys = {}
    try:
        keys["TRUSTMESH_BUYER_SIGN_KEY"] = getpass("Buyer Testnet signing key: ")
        keys["TRUSTMESH_SPONSOR_SIGN_KEY"] = getpass("Sponsor Testnet signing key: ")
        sponsor = SponsorPolicy(revision="stage04-diagnostic", sponsor=SPONSOR, max_fee_microccd=max_fee)
        with httpx.Client(trust_env=False, timeout=8) as client:
            http = ProviderHTTP(client, token)
            request, _, _, header, _ = inspect_challenge(discovery, http, intent, sponsor, clock)
            if not http.can_confirm or request.quote.price_microccd != PRICE:
                raise ChallengeRejected("expected the live Stage 04 settlement route and known demo price")
        env = {**os.environ, **keys}
        env.pop("TRUSTMESH_PROVIDER_TOKEN", None)
        env.pop("TRUSTMESH_CONFIRMATION_TOKEN", None)
        result = subprocess.run(
            ["node", str(PAYMENT_READER.with_name("stage04.mjs")), "--diagnose-only"],
            input=json.dumps({
                "request": request.model_dump(mode="json"), "header": header, "a2aRequestId": http.request_id,
            }), text=True, timeout=115, env=env,
        )
        if result.returncode:
            raise SystemExit("Stage 04 signing diagnostic failed. No submission was attempted.")
    except (IdentityRejected, QuoteUnavailable, ChallengeRejected, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Stage 04 diagnostic stopped before submission. {type(exc).__name__}: {exc}") from None
    finally:
        keys.clear()


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose signing, authorize a Testnet purchase or reconcile it")
    parser.add_argument("mode", choices=("diagnose", "pay", "reconcile"))
    parser.add_argument("--state", type=Path, help="Private persistent directory for the buyer journal")
    parser.add_argument("--purchase-id", type=UUID)
    parser.add_argument("--max-fee-microccd", type=int)
    parser.add_argument("--registry-reader", type=Path, default=NODE_READER)
    parser.add_argument("--direct", action="store_true", help="Select the pinned provider and verify finalized identity")
    args = parser.parse_args()
    paying = args.mode == "pay"
    signing = args.mode in ("diagnose", "pay")
    if signing and (not sys.stdin.isatty() or not args.max_fee_microccd or not 0 < args.max_fee_microccd < 2**53):
        parser.error("diagnose and pay need an interactive terminal and --max-fee-microccd")
    discovery_type = DirectPinnedDiscovery if args.direct else PinnedDiscovery
    discovery = discovery_type(IdentityPin(token_id=1980, provider_origin=ORIGIN, owner=RECIPIENT,
                                            recipient=RECIPIENT),
                                partial(read_finalized_agent, reader=args.registry_reader))
    clock = lambda: int(time.time())
    intent = Intent(purchase_id=args.purchase_id or uuid4(), buyer=PAYER, service=SERVICE, inputs=INPUTS)
    if args.mode == "diagnose":
        if args.state is not None or args.purchase_id is not None:
            parser.error("diagnose uses a fresh quote and does not open a buyer journal")
        diagnose(discovery, intent, args.max_fee_microccd, clock)
        return
    if args.state is None:
        parser.error("pay and reconcile need --state")
    if not paying and (not args.purchase_id or not args.state.is_dir()):
        parser.error("reconcile needs the original --state directory and --purchase-id")
    args.state.mkdir(parents=True, exist_ok=True)
    store = Store(args.state / "buyer.sqlite3")
    purchase_id = str(intent.purchase_id)
    # This demo allows one persisted attempt per buyer state directory. Always reconcile a
    # previous attempt before considering a separately approved run.
    with store.transaction() as db:
        if paying and db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone():
            parser.exit(1, "An attempt already exists in this directory. Reconcile it first.\n")
    print(json.dumps({"purchase_id": purchase_id, "mode": args.mode}), flush=True)
    fee = fee_preview(args.max_fee_microccd) if paying else None
    confirmation_token = getpass("Facilitator confirmation token: ")
    buyer_token = getpass("Provider bearer token: ")
    if len(confirmation_token) < 32 or confirmation_token == buyer_token or not buyer_token:
        parser.exit(1, "Distinct provider and facilitator credentials are required.\n")
    keys = {}
    if paying:
        keys["TRUSTMESH_BUYER_SIGN_KEY"] = getpass("Buyer Testnet signing key: ")
        keys["TRUSTMESH_SPONSOR_SIGN_KEY"] = getpass("Sponsor Testnet signing key: ")
    with httpx.Client(trust_env=False, timeout=8) as client:
        http = ProviderHTTP(client, buyer_token)
        bridge = LocalBridge(http, args.state.resolve() / f"{purchase_id}.jsonl", confirmation_token, keys)
        payment = ChallengeCheckedPayment(discovery, bridge.unpaid, bridge.submit_checked, bridge.reconcile, clock)
        workflow = Workflow(store, discovery, http, payment, bridge, clock, single_attempt=True)
        try:
            if paying:
                sponsor = SponsorPolicy(revision="stage04-owner-fee", sponsor=SPONSOR,
                                        max_fee_microccd=args.max_fee_microccd)
                provider, quote = verified_quote(discovery, http, intent, clock)
                reason = denial_reason(intent, provider, POLICY, quote, sponsor, None, clock())
                if reason != "approval_required":
                    parser.exit(1, f"Quote rejected. {reason}\n")
                if quote.price_microccd != PRICE:
                    parser.exit(1, "The quote differs from the approved 0.10 test CCD demo price.\n")
                quote_sha256 = digest(quote)
                print(json.dumps({
                    "request_id": http.request_id, "quote_id": str(quote.quote_id),
                    "purchase_id": purchase_id, "quote_sha256": quote_sha256, "quote_expiry": quote.expiry,
                    "resource": str(quote.resource), "network": quote.network, "payer": PAYER,
                    "amount_microccd": quote.price_microccd, "recipient": quote.recipient, "sponsor": quote.sponsor,
                    "estimated_fee_microccd": fee["estimatedSponsorFeeMicroCCD"],
                    "fee_block": fee["finalizedBlock"], "max_fee_microccd": sponsor.max_fee_microccd,
                }, indent=2))
                if input(f"Type PAY {purchase_id} to authorize this one quote: ") != f"PAY {purchase_id}":
                    parser.exit(1, "Purchase approval declined.\n")
                approval = Approval(approval_id=uuid4(), policy_revision=POLICY.revision,
                                    quote_sha256=quote_sha256, expires_at=quote.expiry)
                result = workflow.purchase(intent, POLICY, PAYER, sponsor, approval)
            else:
                result = workflow.recover(intent)
                if result.state == "completed":
                    with store.transaction() as db:
                        row = store.result(db, purchase_id)
                    request = PaymentRequest.model_validate_json(row["request"])
                    if bridge.retrieve(request.quote, result.receipt) != result.report:
                        raise DeliveryUnavailable("retrieved report differs from stored report")
        except (IdentityRejected, QuoteUnavailable, DeliveryUnavailable, LookupError) as exc:
            parser.exit(1, f"Stage 04 stopped. {exc}\n")
        finally:
            keys.clear()
        print(json.dumps({"state": result.state, "reason": result.reason,
                          "receipt": result.receipt.model_dump(mode="json") if result.receipt else None,
                          "report_sha256": result.report_sha256}, indent=2))
        if result.state != "completed":
            parser.exit(1)


if __name__ == "__main__":
    main()
