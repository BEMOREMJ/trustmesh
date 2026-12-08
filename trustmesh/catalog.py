"""Service definitions and synthetic reports for the private storefront."""

from dataclasses import dataclass
from uuid import uuid5

from .contracts import SERVICE, Quote, Receipt, Report, Service, SupplierInput, TaskInput
from .fixtures import INPUTS, FixtureFulfillment


@dataclass(frozen=True)
class CatalogService:
    title: str
    description: str
    inputs: TaskInput
    disclosure: tuple[tuple[str, str], ...]
    price_microccd: int
    indicators: tuple[str, ...] = ()
    assessment: str = ""

    def public_data(self, service_id: Service) -> dict:
        return {
            "id": service_id, "title": self.title, "description": self.description,
            "disclosure": self.disclosure, "price_microccd": self.price_microccd,
            "testnet_candidate": service_id == SERVICE,
        }


CATALOG: dict[Service, CatalogService] = {
    SERVICE: CatalogService(
        "Café location report",
        "Assess a potential café site using demand, occupancy costs, and a practical next step.",
        INPUTS, (("Area", "Westlands"), ("Business type", "Café")), 100_000,
    ),
    "cafe-competitors-v1": CatalogService(
        "Competitor snapshot",
        "See how nearby cafés are positioned, what they charge, and where there may be room to stand out.",
        INPUTS, (("Area", "Westlands"), ("Business type", "Café")), 80_000,
        ("Sample office café · KES 350–550 lunch menu",
         "Sample specialty café · KES 450–650 lunch menu",
         "Sample bakery café · KES 250–400 takeaway menu"),
        "Test a weekday lunch bundle and fast pickup with office workers.",
    ),
    "cafe-suppliers-v1": CatalogService(
        "Supplier shortlist",
        "Compare coffee suppliers by delivery coverage, order minimums, and lead times.",
        SupplierInput(product_category="coffee", delivery_area="Westlands"),
        (("Product category", "Coffee"), ("Delivery area", "Westlands")), 120_000,
        ("Sample supplier A · Westlands delivery · 2 kg minimum · 2 business days",
         "Sample supplier B · Westlands delivery · 5 kg minimum · next-day delivery",
         "Sample supplier C · Westlands delivery · 1 kg minimum · weekly delivery"),
        "Compare tasting samples and confirm delivery terms before ordering.",
    ),
}


class CatalogFulfillment(FixtureFulfillment):
    def retrieve(self, quote: Quote, receipt: Receipt) -> Report:
        service_id = quote.intent.service
        if service_id == SERVICE:
            return super().retrieve(quote, receipt)

        service = CATALOG[service_id]
        purchase_id = quote.intent.purchase_id
        return Report(
            schema_version="1", report_id=uuid5(purchase_id, "report"),
            purchase_id=purchase_id, inputs=quote.intent.inputs, evidence_basis="synthetic_fixture",
            source=f"trustmesh-fixture/{service_id}", indicators=service.indicators,
            assessment=service.assessment,
            limitation="Sample data only. Entries and prices are illustrative.",
        )
