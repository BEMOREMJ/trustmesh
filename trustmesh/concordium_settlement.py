"""Read a public finalized transfer using the pinned Concordium node adapter."""

import json
import subprocess
from pathlib import Path
from uuid import UUID

from .contracts import NETWORK, PaymentRequest, Receipt

NODE_READER = Path(__file__).resolve().parent.parent / "contracts" / "payment" / "finalized.mjs"


class ConcordiumSettlementNode:
    def require_network(self) -> None:
        try:
            response = subprocess.run(
                ["node", str(NODE_READER), "--check-network"], capture_output=True, check=True, timeout=12,
            )
            if json.loads(response.stdout)["network"] != NETWORK:
                raise ValueError("unexpected network")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise RuntimeError("paid routes require a reachable Concordium Testnet node") from None

    def finalized_receipt(self, request: PaymentRequest, tx_hash: str) -> Receipt | None:
        return self.read(tx_hash, request.attempt_id, request.quote_sha256)

    def read(self, tx_hash: str, attempt_id: UUID, quote_sha256: str) -> Receipt | None:
        try:
            response = subprocess.run(
                ["node", str(NODE_READER), tx_hash], capture_output=True, check=True, timeout=15,
            )
            evidence = json.loads(response.stdout)
            if evidence is None:
                return None
            for field in ("amount_microccd", "fee_microccd"):
                value = evidence[field]
                if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
                    raise ValueError("invalid amount encoding")
                evidence[field] = int(value)
            return Receipt(
                attempt_id=attempt_id, quote_sha256=quote_sha256, **evidence,
            )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise TimeoutError("finalized transaction evidence unavailable") from None
