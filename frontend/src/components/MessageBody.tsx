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
 * control. `who` names the message the toggle belongs to ("Show more: Eng"), so a page of rows offers
 * distinct accessible names instead of a run of identical "Show more" buttons. */
export default function MessageBody({ text, label, who, className = "" }: { text: string; label?: ReactNode; who?: string; className?: string }) {
  const [expanded, setExpanded] = useState(false);
  const bodyId = useId();
  const full = text ?? "";
  const clampable = previewNeeded(full);
  const shown = expanded || !clampable ? full : previewText(full);
  const action = `${expanded ? "Show less" : "Show more"}${who ? `: ${who}` : ""}`;
  return (
    <div className={className}>
      <div id={bodyId} className="min-w-0 whitespace-pre-wrap break-words font-sans text-[13px] leading-relaxed">
        {label}{shown}
      </div>
      {clampable && (
        <button type="button" aria-expanded={expanded} aria-controls={bodyId} aria-label={action} title={action}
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
