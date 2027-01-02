import { useId, useState, type ReactNode } from "react";
import { ChevronDownIcon, ChevronRightIcon } from "./icons";
import { previewNeeded, previewText } from "../lib/messagePreview";

/** A message body on the bot page: the first few lines by default, with a real, keyboard-reachable button
 * to reveal the rest.
 *
 * The text is a React child (auto-escaped by React), never `dangerouslySetInnerHTML`, so an operator can
 * read a hostile message safely. Clamping is by value (`previewText`), so the button appears exactly when
 * something is hidden and never hides content that has no way back — a short body renders whole, no toggle.
 * The button is a native `<button aria-expanded>` with an icon and a word, not a click-only or colour-only
 * control. */
export default function MessageBody({ text, label, className = "" }: { text: string; label?: ReactNode; className?: string }) {
  const [expanded, setExpanded] = useState(false);
  const bodyId = useId();
  const full = text ?? "";
  const clampable = previewNeeded(full);
  const shown = expanded || !clampable ? full : previewText(full);
  return (
    <div className={className}>
      <div id={bodyId} className="min-w-0 whitespace-pre-wrap break-words font-sans text-[13px] leading-relaxed">
        {label}{shown}
      </div>
      {clampable && (
        <button type="button" aria-expanded={expanded} aria-controls={bodyId}
          className="mt-1 inline-flex items-center gap-1 rounded-ui text-xs text-muted hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
          onClick={() => setExpanded((v) => !v)}>
          {expanded
            ? <ChevronDownIcon className="h-3 w-3 shrink-0" aria-hidden />
            : <ChevronRightIcon className="h-3 w-3 shrink-0" aria-hidden />}
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
    </div>
  );
}
