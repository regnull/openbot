/**
 * Bot Busy Indicator — "Quiet Presence"
 *
 * A dignified, minimal in-progress state shown inline in the thread message list while
 * a bot is working on the thread. Uses a single pulsing dot + status text to communicate
 * activity without demanding attention.
 *
 * It is shown for a run that has produced no content yet (no tool calls, no streaming
 * text), so it is the first thing a reader sees after opening a thread with an in-flight
 * run. That is why it must say what the run is *actually* doing: `GET /threads/{id}`
 * returns open runs without their event transcript, so a freshly opened or switched-to
 * thread has a live run here with no events in hand. Labelling every such run "waiting"
 * told the reader a running bot was merely queued until the first `run.event` arrived and
 * the RunCard took over.
 *
 * Replaces ThinkingPlaceholder for queued/running runs with no content yet.
 * Fades out smoothly when the bot finishes, and supports reduced-motion preferences.
 */
import { useCallback, useEffect, useImperativeHandle, useRef, useState, forwardRef } from "react";
import Avatar from "./Avatar";

/** The run statuses this indicator renders: a run is either picked up (running) or not yet (queued). */
type Status = "queued" | "running" | "timed_out";

interface Props {
  botName: string;
  icon?: string | null;
  status?: Status;
}

/** Imperative handle exposed so a parent can trigger the exit transition. */
export interface BotBusyIndicatorHandle {
  /** Trigger the exit fade-out animation. */
  exit: () => void;
}

/**
 * One word per state, shared by the visible text, the screen-reader label and the hover
 * title, so the state is never conveyed by the pulsing dot alone.
 */
const WORDING: Record<Status, { label: string; aria: string; title: string }> = {
  running: { label: "running\u2026", aria: "running", title: "This bot is running now" },
  queued: { label: "queued\u2026", aria: "queued", title: "Waiting for a run slot" },
  timed_out: { label: "Timed out", aria: "timed out", title: "This run timed out" },
};

/**
 * BotBusyIndicator
 *
 * Renders an inline message-sheet with the bot's avatar, a pulsing dot, and
 * status text. The parent calls `ref.current.exit()` to start the fade-out
 * and receives `onTransitionComplete` when the animation finishes.
 *
 * For the simpler case (MessageList), the indicator is simply unmounted when
 * the run gets content — no imperative handle needed. The exit animation is
 * used when the parent wants a smooth visual transition (e.g. in a run card
 * that replaces the indicator in-place).
 */
const BotBusyIndicator = forwardRef<BotBusyIndicatorHandle, Props & { onTransitionComplete?: () => void }>(
  function BotBusyIndicator({ botName, icon, status = "running", onTransitionComplete }, ref) {
    const [exiting, setExiting] = useState(false);
    const [hidden, setHidden] = useState(false);
    const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

    const exit = useCallback(() => {
      if (exiting || hidden) return;
      setExiting(true);
      timerRef.current = setTimeout(() => {
        setHidden(true);
        onTransitionComplete?.();
      }, 320);
    }, [exiting, hidden, onTransitionComplete]);

    useImperativeHandle(ref, () => ({ exit }), [exit]);

    useEffect(() => () => { if (timerRef.current) clearTimeout(timerRef.current); }, []);

    if (hidden) return null;

    const wording = WORDING[status] ?? WORDING.running;

    return (
      <div
        className={`bot-busy-indicator message-sheet message-assistant flex items-center gap-3 ${exiting ? "bot-busy-exit" : ""}`}
        role="status"
        aria-live="polite"
        aria-label={`${botName} is ${wording.aria}`}
      >
        <Avatar name={botName} kind="bot" icon={icon} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="bot-busy-dot shrink-0" aria-hidden="true" />
            <span className="truncate text-[13px] leading-snug text-muted">
              <span className="font-medium text-fg">{botName}</span>{" "}
              <span className="text-faint">—</span>{" "}
              <span data-run-status={status} title={wording.title}>{wording.label}</span>
            </span>
          </div>
        </div>
      </div>
    );
  }
);

export default BotBusyIndicator;
