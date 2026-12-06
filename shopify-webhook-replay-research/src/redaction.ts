/**
 * PII and secret redaction.
 *
 * Shopify product webhooks can carry a customer-adjacent object graph. This
 * research only needs product/variant price facts, not identities, so every
 * capture is redacted on the way IN - before it is written to disk. That
 * ordering matters: redacting at read time would leave plaintext PII in the
 * SQLite file and every backup of it.
 */
import { createHmac } from "node:crypto";

export interface RedactionReport {
  /** Redacted body, still valid JSON when the input was JSON. */
  body: string;
  /** Number of fields replaced; recorded in the audit log as evidence. */
  redactionCount: number;
  /** Field paths that were redacted (paths only, never values). */
  paths: string[];
}

const SECRET_KEY_PATTERN = /(^|_)(token|secret|password|passwd|api_key|apikey|authorization|cookie)($|_)/i;

/** Keys whose values are personal data we do not need for the price demo. */
const PII_KEY_PATTERN =
  /^(email|phone|customer|first_name|last_name|name|address|addresses|billing_address|shipping_address|note|note_attributes|browser_ip|client_details)$/i;

function stablePseudonym(value: string): string {
  // Pseudonymize instead of deleting so a capture keeps referential integrity
  // (same customer -> same placeholder) with no identity behind it.
  return `redacted-${createHmac("sha256", "pii-redaction").update(value).digest("hex").slice(0, 12)}`;
}

function redactNode(node: unknown, path: string, report: RedactionReport): unknown {
  if (Array.isArray(node)) {
    return node.map((entry, index) => redactNode(entry, `${path}[${index}]`, report));
  }
  if (node && typeof node === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
      const childPath = path ? `${path}.${key}` : key;
      if (SECRET_KEY_PATTERN.test(key) && (typeof value === "string" || typeof value === "number")) {
        out[key] = "[redacted-secret]";
        report.redactionCount += 1;
        report.paths.push(childPath);
        continue;
      }
      if (PII_KEY_PATTERN.test(key)) {
        if (typeof value === "string" || typeof value === "number") {
          out[key] = stablePseudonym(String(value));
          report.redactionCount += 1;
          report.paths.push(childPath);
          continue;
        }
        // A PII object (shipping_address, customer, ...) keeps its shape but every leaf
        // value under it is personal data: address1/city/zip are not named by the key
        // pattern, so redact by position instead of leaking them in plaintext.
        out[key] = pseudonymizeLeaves(value, childPath, report);
        continue;
      }
      out[key] = redactNode(value, childPath, report);
    }
    return out;
  }
  return node;
}

/** Replaces every primitive leaf in a subtree with a stable pseudonym. */
function pseudonymizeLeaves(node: unknown, path: string, report: RedactionReport): unknown {
  if (Array.isArray(node)) {
    return node.map((entry, index) => pseudonymizeLeaves(entry, `${path}[${index}]`, report));
  }
  if (node && typeof node === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
      const childPath = `${path}.${key}`;
      if (SECRET_KEY_PATTERN.test(key) && (typeof value === "string" || typeof value === "number")) {
        out[key] = "[redacted-secret]";
        report.redactionCount += 1;
        report.paths.push(childPath);
        continue;
      }
      out[key] = pseudonymizeLeaves(value, childPath, report);
    }
    return out;
  }
  if (typeof node === "string" || typeof node === "number") {
    report.redactionCount += 1;
    report.paths.push(path);
    return stablePseudonym(String(node));
  }
  // Booleans and nulls carry no identity; keeping them preserves the object shape.
  return node;
}

/**
 * Redacts a JSON webhook body. Non-JSON bodies are returned unchanged: the
 * demo only consumes JSON topics, and re-encoding an opaque body would change
 * the bytes the HMAC is computed over.
 */
export function redactWebhookBody(rawBody: string): RedactionReport {
  const report: RedactionReport = { body: rawBody, redactionCount: 0, paths: [] };
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawBody);
  } catch {
    return report;
  }
  report.body = JSON.stringify(redactNode(parsed, "", report));
  return report;
}

export interface RedactionPolicy {
  keepProductFields: boolean;
  pseudonymizeCustomers: boolean;
}

export const DEFAULT_POLICY: RedactionPolicy = {
  keepProductFields: true,
  pseudonymizeCustomers: true,
};

/** Asserts a persisted capture holds no plaintext PII markers. */
export function assertNoPii(body: string, needles: string[] = []): { ok: boolean; found: string[] } {
  const found = needles.filter((needle) => needle.length > 0 && body.includes(needle));
  return { ok: found.length === 0, found };
}
