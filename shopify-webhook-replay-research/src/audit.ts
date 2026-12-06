/**
 * Append-only structured audit log (NDJSON).
 *
 * Every authorization decision, verification result and mutation is written
 * here BEFORE the action it describes is attempted (see ReplayEngine), so a
 * crash mid-run still leaves a record of what was about to happen. The file is
 * never rewritten or truncated by the harness.
 */
import { appendFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";

export type AuditEvent =
  | "capture.received"
  | "capture.rejected"
  | "replay.requested"
  | "replay.authorization"
  | "replay.verdict"
  | "mutation.planned"
  | "mutation.applied"
  | "mutation.verified"
  | "mutation.skipped"
  | "restore.verified"
  | "replay.completed"
  | "replay.failed";

export interface AuditEntry {
  ts: string;
  researchId: string;
  event: AuditEvent;
  captureId?: string;
  sourceShop?: string;
  targetShop?: string;
  dryRun?: boolean;
  detail: Record<string, unknown>;
}

export class AuditLog {
  private lineCount = 0;

  constructor(private readonly path: string) {
    mkdirSync(dirname(path), { recursive: true });
  }

  append(entry: Omit<AuditEntry, "ts">): number {
    const line: AuditEntry = { ts: new Date().toISOString(), ...entry };
    appendFileSync(this.path, `${JSON.stringify(line)}\n`, { encoding: "utf8" });
    this.lineCount += 1;
    return this.lineCount;
  }

  get lines(): number {
    return this.lineCount;
  }
}
