/**
 * Deterministic mock Shopify Admin API.
 *
 * Implements the same `ShopClient` interface as the live client, so the replay
 * engine, the restore verification and the tests all run the SAME code path in
 * mock mode that a live run would take. Nothing here reaches the network.
 *
 * Every call is recorded, which is how the dry-run test proves that a dry run
 * issued no writes at all.
 */
import type { ProductSnapshot, ShopClient } from "./types.js";

export interface MockCall {
  shop: string;
  op: "read" | "write";
  variantId: string;
  price: string;
}

export class MockShopClient implements ShopClient {
  readonly calls: MockCall[] = [];
  private readonly prices = new Map<string, ProductSnapshot>();

  constructor(
    readonly shopDomain: string,
    initial: { variantId: string; productId: string; price: string; title?: string }[] = [],
  ) {
    for (const entry of initial) {
      this.prices.set(entry.variantId, {
        variantId: entry.variantId,
        productId: entry.productId,
        price: entry.price,
        title: entry.title ?? "Research Test Product",
      });
    }
  }

  async getProductVariantPrice(variantId: string): Promise<ProductSnapshot> {
    const snapshot = this.prices.get(variantId);
    if (!snapshot) throw new Error(`variant ${variantId} not found in shop ${this.shopDomain}`);
    this.calls.push({ shop: this.shopDomain, op: "read", variantId, price: snapshot.price });
    return { ...snapshot };
  }

  async setProductVariantPrice(variantId: string, price: string): Promise<ProductSnapshot> {
    const snapshot = this.prices.get(variantId);
    if (!snapshot) throw new Error(`variant ${variantId} not found in shop ${this.shopDomain}`);
    const updated = { ...snapshot, price };
    this.prices.set(variantId, updated);
    this.calls.push({ shop: this.shopDomain, op: "write", variantId, price });
    return { ...updated };
  }

  reads(): number {
    return this.calls.filter((call) => call.op === "read").length;
  }

  writes(): number {
    return this.calls.filter((call) => call.op === "write").length;
  }
}

/**
 * Mock Admin API wired over the network for the capture/replay E2E: the
 * replay engine talks HTTP to a real local server, and that server forwards to
 * this in-memory store. Keeping it HTTP (not a direct function call) means the
 * E2E exercises the same request/response shape a live store would.
 */
export interface MockAdminServerState {
  prices: Map<string, ProductSnapshot>;
  calls: MockCall[];
}
