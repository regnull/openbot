/** Shared types for the authorized Shopify webhook-replay research harness. */

export type Mode = "mock" | "live";

/** The unsigned headers that accompany a signed Shopify delivery. */
export interface CapturedHeaders {
  topic: string;
  /** From X-Shopify-Shop-Domain. NOT covered by the HMAC. */
  shopDomain: string;
  webhookId: string;
  apiVersion: string;
  eventId: string;
  triggeredAt: string;
}

export interface CapturedDelivery {
  id: string;
  researchId: string;
  receivedAt: string;
  headers: CapturedHeaders;
  /** The signature header, replayable as-is. It is a signature, not a secret. */
  hmac: string;
  /** Byte-exact body the HMAC was computed over. */
  rawBody: string;
  bodySha256: string;
  redactionCount: number;
}

/** Operator authorization record. Signed so it cannot be hand-edited. */
export interface Attestation {
  statement: string;
  researchId: string;
  operator: string;
  sourceShops: string[];
  targetShops: string[];
  issuedAt: string;
  signature: string;
}

export type AttestationPayload = Omit<Attestation, "signature">;

export interface ProductSnapshot {
  variantId: string;
  productId: string;
  price: string;
  title: string;
}

/** The only Admin API surface this harness uses. */
export interface ShopClient {
  readonly shopDomain: string;
  getProductVariantPrice(variantId: string): Promise<ProductSnapshot>;
  setProductVariantPrice(variantId: string, price: string): Promise<ProductSnapshot>;
}

export interface ReplayCheck {
  name: string;
  passed: boolean;
  detail: string;
}

export interface ReplayVerdict {
  accepted: boolean;
  reason: string;
  checks: ReplayCheck[];
}

export interface MutationOutcome {
  action: "price_change" | "price_restore";
  plannedPrice: string;
  beforePrice: string;
  afterPrice: string;
  /**
   * For a dry run this means "the price is still the pre-run price".
   * For a write it means the readback matched what was requested.
   */
  verified: boolean;
  dryRun: boolean;
  auditLine: number;
}

export interface ReplayReport {
  researchId: string;
  captureId: string;
  sourceShop: string;
  targetShop: string;
  dryRun: boolean;
  attestationVerified: boolean;
  verdict: ReplayVerdict;
  mutations: MutationOutcome[];
  restoreVerified: boolean;
  startedAt: string;
  finishedAt: string;
  evidencePath: string | null;
}

export interface PacingDecision {
  waitedMs: number;
  mutationsRemaining: number;
}
