import type { Thread } from "../api/types";
import { STATUS_DOT_BASE } from "../lib/statusDot";
import { THREAD_STATUS_DOT, THREAD_STATUS_LABEL, threadStatus } from "../lib/threadStatus";

/**
 * The per-thread status dot: running (pulsing green), waiting (blue), cron active (yellow),
 * done (grey). Colour alone is not the message — the label rides on `title` and `aria-label`
 * so a screen reader and a hover both say the state in words.
 */
export default function ThreadStatusDot({ thread, className = "" }: { thread: Pick<Thread, "active" | "waiting" | "cron_active">; className?: string }) {
  const status = threadStatus(thread);
  const label = THREAD_STATUS_LABEL[status];
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-status={status}
      className={`inline-block ${STATUS_DOT_BASE} ${THREAD_STATUS_DOT[status]} ${className}`}
    />
  );
}
