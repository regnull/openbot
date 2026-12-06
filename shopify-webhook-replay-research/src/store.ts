/**
 * Persistent capture store.
 *
 * Design notes that matter for the hypothesis:
 *
 * - The ORIGINAL raw body is stored byte-exact. The HMAC is computed over
 *   those bytes, so any reformatting (pretty-printing, key reordering) would
 *   break replay. This is why captures are not "cleaned up" in place.
 * - Bodies are encrypted at rest (AES-256-GCM) with a key derived from
 *   CAPTURE_SECRET, so a stray copy of the .db file does not leak bodies.
 * - A separate `disclosure_body` column keeps the PII-redacted copy that is
 *   safe to attach to a bug report or share with a store owner.
 */
import { createCipheriv, createDecipheriv, randomBytes, scryptSync } from "node:crypto";
import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { DatabaseSync } from "node:sqlite";
import type { CapturedDelivery, CapturedHeaders } from "./types.js";

const SCRYPT_SALT = "shopify-webhook-replay-research/capture/v1";

export function deriveKey(secret: string): Buffer {
  return scryptSync(secret, SCRYPT_SALT, 32);
}

export function encryptBody(plaintext: string, key: Buffer): string {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  const ciphertext = Buffer.concat([cipher.update(plaintext, "utf8"), cipher.final()]);
  const tag = cipher.getAuthTag();
  return `v1.${iv.toString("base64")}.${tag.toString("base64")}.${ciphertext.toString("base64")}`;
}

export function decryptBody(payload: string, key: Buffer): string {
  const [version, ivB64, tagB64, dataB64] = payload.split(".");
  if (version !== "v1" || !ivB64 || !tagB64 || !dataB64) {
    throw new Error("capture body is not a v1 encrypted payload");
  }
  const decipher = createDecipheriv("aes-256-gcm", key, Buffer.from(ivB64, "base64"));
  decipher.setAuthTag(Buffer.from(tagB64, "base64"));
  return Buffer.concat([decipher.update(Buffer.from(dataB64, "base64")), decipher.final()]).toString("utf8");
}

interface CaptureRow {
  id: string;
  research_id: string;
  received_at: string;
  source_shop: string;
  topic: string;
  webhook_id: string;
  api_version: string;
  event_id: string;
  triggered_at: string;
  hmac: string;
  body_sha256: string;
  redaction_count: number;
  raw_body_enc: string;
  disclosure_body: string;
}

export interface RecordCaptureInput {
  researchId: string;
  headers: CapturedHeaders;
  hmac: string;
  rawBody: string;
  bodySha256: string;
  redactionCount: number;
  disclosureBody: string;
  id?: string;
}

export class CaptureStore {
  private readonly db: DatabaseSync;
  private readonly key: Buffer;

  constructor(dbPath: string, captureSecret: string) {
    mkdirSync(dirname(dbPath), { recursive: true });
    this.db = new DatabaseSync(dbPath);
    this.key = deriveKey(captureSecret);
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS captures (
        id TEXT PRIMARY KEY,
        research_id TEXT NOT NULL,
        received_at TEXT NOT NULL,
        source_shop TEXT NOT NULL,
        topic TEXT NOT NULL,
        webhook_id TEXT NOT NULL,
        api_version TEXT NOT NULL,
        event_id TEXT NOT NULL,
        triggered_at TEXT NOT NULL,
        hmac TEXT NOT NULL,
        body_sha256 TEXT NOT NULL,
        redaction_count INTEGER NOT NULL,
        raw_body_enc TEXT NOT NULL,
        disclosure_body TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS captures_by_research ON captures(research_id);
      CREATE INDEX IF NOT EXISTS captures_by_shop ON captures(source_shop);
    `);
  }

  /**
   * Persists one signed delivery. `record` is intentionally the only write
   * path: every capture is encrypted, hashed and counted in the same place,
   * so no caller can forget a step.
   */
  record(input: RecordCaptureInput): CapturedDelivery {
    const id = input.id ?? `cap_${randomBytes(8).toString("hex")}`;
    const receivedAt = new Date().toISOString();
    this.db
      .prepare(
        `INSERT INTO captures (
           id, research_id, received_at, source_shop, topic, webhook_id, api_version,
           event_id, triggered_at, hmac, body_sha256, redaction_count, raw_body_enc, disclosure_body
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      )
      .run(
        id,
        input.researchId,
        receivedAt,
        input.headers.shopDomain,
        input.headers.topic,
        input.headers.webhookId,
        input.headers.apiVersion,
        input.headers.eventId,
        input.headers.triggeredAt,
        input.hmac,
        input.bodySha256,
        input.redactionCount,
        encryptBody(input.rawBody, this.key),
        input.disclosureBody,
      );

    return {
      id,
      researchId: input.researchId,
      receivedAt,
      headers: input.headers,
      hmac: input.hmac,
      rawBody: input.rawBody,
      bodySha256: input.bodySha256,
      redactionCount: input.redactionCount,
    };
  }

  list(researchId: string): Omit<CapturedDelivery, "rawBody">[] {
    const rows = this.db
      .prepare(
        `SELECT id, research_id, received_at, source_shop, topic, webhook_id, api_version,
                event_id, triggered_at, hmac, body_sha256, redaction_count
         FROM captures WHERE research_id = ? ORDER BY received_at`,
      )
      .all(researchId) as unknown as CaptureRow[];
    return rows.map((row) => this.toDeliverySummary(row));
  }

  get(id: string): CapturedDelivery | null {
    const row = this.db.prepare(`SELECT * FROM captures WHERE id = ?`).get(id) as CaptureRow | undefined;
    if (!row) return null;
    return {
      ...this.toDeliverySummary(row),
      rawBody: decryptBody(row.raw_body_enc, this.key),
    };
  }

  /** The PII-redacted copy used for reports and store-owner disclosure. */
  disclosure(id: string): string | null {
    const row = this.db.prepare(`SELECT disclosure_body FROM captures WHERE id = ?`).get(id) as
      | { disclosure_body: string }
      | undefined;
    return row ? row.disclosure_body : null;
  }

  count(researchId: string): number {
    const row = this.db.prepare(`SELECT COUNT(*) AS n FROM captures WHERE research_id = ?`).get(researchId) as
      | { n: number }
      | undefined;
    return row ? Number(row.n) : 0;
  }

  close(): void {
    this.db.close();
  }

  private toDeliverySummary(row: CaptureRow): Omit<CapturedDelivery, "rawBody"> {
    return {
      id: row.id,
      researchId: row.research_id,
      receivedAt: row.received_at,
      headers: {
        topic: row.topic,
        shopDomain: row.source_shop,
        webhookId: row.webhook_id,
        apiVersion: row.api_version,
        eventId: row.event_id,
        triggeredAt: row.triggered_at,
      },
      hmac: row.hmac,
      bodySha256: row.body_sha256,
      redactionCount: Number(row.redaction_count),
    };
  }
}
