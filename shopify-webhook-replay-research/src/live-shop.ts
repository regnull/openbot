/**
 * Live Admin API client (used only in `SHOPIFY_MODE=live`).
 *
 * Talks to the GraphQL Admin API with the session token stored by the
 * installed app. It implements the same two-method `ShopClient` interface as
 * the mock, so the replay engine has no mode-specific branches in the demo
 * action itself.
 *
 * Scope discipline: this file only reads a variant price and writes a variant
 * price. It never touches customers, orders, staff, themes, or payments.
 */
import type { ProductSnapshot, ShopClient } from "./types.js";

const API_VERSION = "2025-01";

interface GraphqlResponse {
  data?: {
    productVariant?: {
      id: string;
      price: string;
      product?: { id: string; title: string };
    };
    productVariantUpdate?: {
      productVariant?: { id: string; price: string; product?: { id: string; title: string } };
      userErrors?: { field: string[]; message: string }[];
    };
  };
  errors?: { message: string }[];
}

export class LiveShopClient implements ShopClient {
  constructor(
    readonly shopDomain: string,
    private readonly accessToken: string,
    private readonly fetcher: typeof fetch = fetch,
  ) {}

  private async query<T>(query: string, variables: Record<string, unknown>): Promise<T> {
    const response = await this.fetcher(`https://${this.shopDomain}/admin/api/${API_VERSION}/graphql.json`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-shopify-access-token": this.accessToken,
      },
      body: JSON.stringify({ query, variables }),
    });
    if (!response.ok) {
      // Never include the token or response body verbatim: the body can echo
      // request metadata and we only need the status for the audit log.
      throw new Error(`Admin API responded ${response.status} for ${this.shopDomain}`);
    }
    const payload = (await response.json()) as GraphqlResponse;
    if (payload.errors?.length) {
      throw new Error(`Admin API error: ${payload.errors.map((error) => error.message).join("; ")}`);
    }
    return payload.data as T;
  }

  async getProductVariantPrice(variantId: string): Promise<ProductSnapshot> {
    const data = await this.query<NonNullable<GraphqlResponse["data"]>>(
      `query ResearchVariantPrice($id: ID!) {
         productVariant(id: $id) { id price product { id title } }
       }`,
      { id: variantId },
    );
    const variant = data.productVariant;
    if (!variant) throw new Error(`variant ${variantId} not found in ${this.shopDomain}`);
    return {
      variantId: variant.id,
      productId: variant.product?.id ?? "",
      price: variant.price,
      title: variant.product?.title ?? "",
    };
  }

  async setProductVariantPrice(variantId: string, price: string): Promise<ProductSnapshot> {
    const data = await this.query<NonNullable<GraphqlResponse["data"]>>(
      `mutation ResearchSetVariantPrice($id: ID!, $price: Money!) {
         productVariantUpdate(input: { id: $id, price: $price }) {
           productVariant { id price product { id title } }
           userErrors { field message }
         }
       }`,
      { id: variantId, price },
    );
    const result = data.productVariantUpdate;
    if (result?.userErrors?.length) {
      throw new Error(`price update rejected: ${result.userErrors.map((error) => error.message).join("; ")}`);
    }
    const variant = result?.productVariant;
    if (!variant) throw new Error("price update returned no variant");
    return {
      variantId: variant.id,
      productId: variant.product?.id ?? "",
      price: variant.price,
      title: variant.product?.title ?? "",
    };
  }
}
