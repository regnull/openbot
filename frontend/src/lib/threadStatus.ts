import type { Thread } from "../api/types";

/**
 * One thread's coarse state, for the status dot in the thread list and sidebar.
 *
 * - `running`  a bot is processing this thread right now (a live run for a bot here).
 * - `waiting`  a bot in this thread has queued, unpicked mail — usually because it is busy with
 *              another thread. Nothing is running *here*, but this thread is not finished.
 * - `cron`     nothing to process and nobody waiting, but a live scheduled message will post into
 *              this thread by itself, so it is not finished either.
 * - `done`     idle: nothing to process, nobody waiting, no live schedule.
 */
export type ThreadStatus = "running" | "waiting" | "cron" | "done";

/**
 * Derive the status from the three server signals, in precedence order:
 * running > waiting > cron > done. `active` is the live-run flag the backend already exposes;
 * `waiting` and `cron_active` are the two new per-thread booleans on ThreadOut. All three are
 * optional, so a page rendered against an older backend degrades to `done`.
 */
export function threadStatus(t: Pick<Thread, "active" | "waiting" | "cron_active">): ThreadStatus {
  if (t.active === true) return "running";
  if (t.waiting === true) return "waiting";
  if (t.cron_active === true) return "cron";
  return "done";
}

/** Human-readable label for a status, used as the dot's title and aria-label (never colour alone). */
export const THREAD_STATUS_LABEL: Record<ThreadStatus, string> = {
  running: "Running",
  waiting: "Waiting",
  cron: "Cron active",
  done: "Done",
};

/** Tailwind classes for the dot: colour per state, with the running dot pulsing. */
export const THREAD_STATUS_DOT: Record<ThreadStatus, string> = {
  running: "bg-ok live-dot",
  waiting: "bg-info",
  cron: "bg-warn",
  done: "bg-line-strong",
};
