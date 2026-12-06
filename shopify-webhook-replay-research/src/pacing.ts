/**
 * Rate limiting / realistic pacing.
 *
 * A replay must not look like a burst. Two independent limits are enforced:
 * a minimum interval between mutations, and a hard cap on mutations per
 * replay. The clock and sleep are injectable so tests stay deterministic
 * (no real waiting) while a live run really does pause.
 */
import type { PacingDecision } from "./types.js";

export class PacingError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PacingError";
  }
}

export interface PacingOptions {
  minIntervalMs: number;
  maxMutations: number;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  onWait?: (ms: number) => void;
}

export class PacingGate {
  private readonly now: () => number;
  private readonly sleep: (ms: number) => Promise<void>;
  private lastMutationAt = 0;
  private mutations = 0;

  constructor(private readonly options: PacingOptions) {
    this.now = options.now ?? (() => Date.now());
    this.sleep = options.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  }

  /** Reserves the next mutation slot, waiting out the minimum interval. */
  async acquire(): Promise<PacingDecision> {
    if (this.mutations >= this.options.maxMutations) {
      throw new PacingError(
        `mutation budget exhausted (${this.mutations}/${this.options.maxMutations}); refusing to exceed the demo contract`,
      );
    }
    const elapsed = this.now() - this.lastMutationAt;
    const waitedMs = this.lastMutationAt === 0 ? 0 : Math.max(0, this.options.minIntervalMs - elapsed);
    if (waitedMs > 0) {
      this.options.onWait?.(waitedMs);
      await this.sleep(waitedMs);
    }
    this.mutations += 1;
    this.lastMutationAt = this.now();
    return { waitedMs, mutationsRemaining: this.options.maxMutations - this.mutations };
  }

  get used(): number {
    return this.mutations;
  }
}
