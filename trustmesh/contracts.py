from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

NETWORK = "ccd:4221332d34e1694168c2a0c0b3fd0f27"
SERVICE = "nairobi-market-location-v1"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Money = Annotated[int, Field(gt=0, le=2**64 - 1)]
Timestamp = Annotated[int, Field(gt=0)]
Network = Literal["ccd:4221332d34e1694168c2a0c0b3fd0f27"]
Service = Literal["nairobi-market-location-v1", "cafe-competitors-v1", "cafe-suppliers-v1"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ReportInput(Record):
    area: Literal["Westlands"]
    category: Literal["cafe"]


class SupplierInput(Record):
    product_category: Literal["coffee"]
    delivery_area: Literal["Westlands"]


TaskInput = ReportInput | SupplierInput


class Intent(Record):
    purchase_id: UUID
    buyer: Identifier
    service: Service
    inputs: TaskInput

    @model_validator(mode="after")
    def check_service_inputs(self):
        expected_type = SupplierInput if self.service == "cafe-suppliers-v1" else ReportInput
        if not isinstance(self.inputs, expected_type):
            raise ValueError("Task data does not match the requested service")
        return self


class Policy(Record):
    revision: Identifier
    service: Service
    allowed_inputs: TaskInput
    price_cap_microccd: Money
    asset: Literal["CCD"]
    approval: Literal["automatic_within_cap", "required"]


class Provider(Record):
    badge: Identifier
    network: Network
    registry_index: Literal[12802]
    registry_subindex: Literal[0]
    status: Literal["active", "revoked", "invalid"]
    origin: HttpUrl
    a2a_url: HttpUrl
    card_sha256: Digest
    finalized_block: Digest
    recipient: Identifier
    protocol: Literal["1.0"]
    registry_owner: Identifier | None = None
    card_uri: HttpUrl | None = None


class Quote(Record):
    quote_id: UUID
    intent: Intent
    badge: Identifier
    origin: HttpUrl
    resource: HttpUrl
    network: Network
    protocol_version: Literal[2]
    scheme: Literal["exact"]
    payment_flow: Literal["upfront"]
    asset: Literal["CCD"]
    price_microccd: Money
    recipient: Identifier
    sponsor: Identifier
    expiry: Timestamp


class Approval(Record):
    # Constructed by a trusted owner-session adapter, never by a model or provider.
    approval_id: UUID
    policy_revision: Identifier
    quote_sha256: Digest
    expires_at: Timestamp


class SponsorPolicy(Record):
    revision: Identifier
    sponsor: Identifier
    max_fee_microccd: Money


class PaymentRequest(Record):
    attempt_id: UUID
    quote: Quote
    quote_sha256: Digest
    policy_revision: Identifier
    buyer_cap_microccd: Money
    provider: Provider
    expected_payer: Identifier
    sponsor_policy: SponsorPolicy
    expires_at: Timestamp


class Receipt(Record):
    attempt_id: UUID
    quote_sha256: Digest
    network: Network
    tx_hash: Digest
    finalized_block: Digest
    outcome: Literal["success"]
    payer: Identifier
    asset: Literal["CCD"]
    amount_microccd: Money
    recipient: Identifier
    sponsor: Identifier
    fee_microccd: Money


class Report(Record):
    schema_version: Literal["1"]
    report_id: UUID
    purchase_id: UUID
    inputs: TaskInput
    evidence_basis: Literal["synthetic_fixture", "attributed_public_observation"]
    source: str
    indicators: tuple[str, ...]
    assessment: str
    limitation: str


class DiscoveryPort(Protocol):
    def discover(self) -> str: ...
    def verify(self, badge: str) -> Provider: ...


class IdentityRejected(Exception):
    """Discovery or verification could not establish a usable identity."""


class QuotePort(Protocol):
    def request_quote(self, provider: Provider, intent: Intent, now: int) -> Quote: ...


class PaymentNotSubmitted(Exception):
    """The payment adapter rejected the attempt before signing or submitting."""


class PaymentPort(Protocol):
    def submit(self, request: PaymentRequest) -> Receipt: ...
    def reconcile(self, request: PaymentRequest) -> Receipt | None: ...


class FulfillmentPort(Protocol):
    def retrieve(self, quote: Quote, receipt: Receipt) -> Report: ...
