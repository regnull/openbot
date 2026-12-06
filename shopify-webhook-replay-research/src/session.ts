/**
 * Minimal session storage keyed by shop domain.
 *
 * The research app needs to remember one session per installed shop. This is
 * deliberately simple and inspectable: a JSON file, no token exchange beyond
 * Shopify's documented OAuth code exchange, and no long-lived admin token
 * minting. Sessions are keyed by the normalized shop domain.
 */
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { normalizeShop } from "./lib.js";

export interface ResearchSession {
  shop: string;
  accessToken: string;
  scope: string;
  installedAt: string;
  /** True when the app was installed by the operator on an owned test store. */
  authorized: boolean;
}

export class SessionStore {
  private sessions = new Map<string, ResearchSession>();

  constructor(private readonly path: string) {
    if (existsSync(path)) {
      const parsed = JSON.parse(readFileSync(path, "utf8")) as ResearchSession[];
      for (const session of parsed) this.sessions.set(normalizeShop(session.shop), session);
    }
  }

  get(shop: string): ResearchSession | null {
    return this.sessions.get(normalizeShop(shop)) ?? null;
  }

  set(session: ResearchSession): void {
    this.sessions.set(normalizeShop(session.shop), { ...session, shop: normalizeShop(session.shop) });
    this.persist();
  }

  list(): ResearchSession[] {
    return [...this.sessions.values()];
  }

  delete(shop: string): void {
    this.sessions.delete(normalizeShop(shop));
    this.persist();
  }

  private persist(): void {
    mkdirSync(dirname(this.path), { recursive: true });
    writeFileSync(this.path, `${JSON.stringify(this.list(), null, 2)}\n`, "utf8");
  }
}

/** The exact scopes the demo needs: read a variant, change its price, restore it. */
export const RESEARCH_SCOPES = ["read_products", "write_products"] as const;

/** Webhook topics the harness captures. Price research needs product changes. */
export const RESEARCH_WEBHOOK_TOPICS = ["PRODUCTS_UPDATE"] as const;
