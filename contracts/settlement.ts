// Stage 03 design contract. Decode and validate at the process boundary.
type Network = "ccd:4221332d34e1694168c2a0c0b3fd0f27";
type IntegerDecimal = `${bigint}`;
type Digest = string;

export interface SubmitExact {
  attemptId: string;
  purchaseId: string;
  quoteId: string;
  quoteSha256: Digest;
  policyRevision: string;
  reservationId: string;
  providerBadge: string;
  cardSha256: Digest;
  providerFinalizedBlock: Digest;
  service: "nairobi-market-location-v1";
  buyerBinding: string;
  resourceUrl: string;
  providerOrigin: string;
  expectedPayer: string;
  network: Network;
  x402Version: 2;
  transactionVersion: 1;
  scheme: "exact";
  paymentFlow: "upfront";
  asset: "CCD";
  priceMicroccd: IntegerDecimal;
  buyerCapMicroccd: IntegerDecimal;
  recipient: string;
  sponsor: string;
  sponsorPolicyRevision: string;
  maxFeeMicroccd: IntegerDecimal;
  expiresAtEpochSeconds: number;
}

export interface ReconcileExact {
  attemptId: string;
  quoteSha256: Digest;
}

export type SettlementResult =
  | { status: "pending"; attemptId: string; journalRef: string; canonicalTxHash?: Digest }
  | {
      status: "terminal_failure";
      attemptId: string;
      proof: "finalized_reject" | "expired_with_proven_non_execution" | "never_signed";
      evidenceRef: string;
    }
  | {
      status: "finalized_success";
      attemptId: string;
      quoteSha256: Digest;
      network: Network;
      canonicalTxHash: Digest;
      finalizedBlock: Digest;
      payer: string;
      recipient: string;
      asset: "CCD";
      amountMicroccd: IntegerDecimal;
      sponsor: string;
      feeMicroccd: IntegerDecimal;
    };

export interface SettlementService {
  submitExact(request: SubmitExact): Promise<SettlementResult>;
  reconcileExact(request: ReconcileExact): Promise<SettlementResult>;
}
