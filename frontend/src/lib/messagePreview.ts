/** How the bot page bounds and previews a bot's message history.
 *
 * A bot's inbox is unbounded, so the page asks the backend for only the newest slice (`BOT_INBOX_LIMIT`,
 * mirrored by `BOT_INBOX_LIMIT` in `backend/openbot/api/bots.py`) and previews each body as a few lines.
 */

/** Newest N messages the bot page requests and renders. Kept in step with the backend's query cap. */
export const BOT_INBOX_LIMIT = 100;

/** Lines shown before the per-message "Show more" toggle. */
export const PREVIEW_LINES = 3;

/** A single line longer than this is clipped as well, so one huge paragraph can't blow past the clamp. */
export const PREVIEW_LINE_CHARS = 240;

/** The collapsed preview of a message body: at most `PREVIEW_LINES` lines, each clipped to
 * `PREVIEW_LINE_CHARS`. Truncating the string (not just the box) makes "there is more" a certainty, so
 * the toggle never hides nothing — a single long line, which CSS line-height clamping alone cannot
 * detect without measuring the rendered box, is clipped here too. */
export function previewText(text: string): string {
  if (!text) return "";
  const lines = text.split("\n").slice(0, PREVIEW_LINES);
  const clipped = lines.map((line) => (line.length > PREVIEW_LINE_CHARS ? line.slice(0, PREVIEW_LINE_CHARS) : line));
  return clipped.join("\n");
}

/** Whether a body has anything hidden by the preview: i.e. the preview differs from the full text.
 * Short bodies render in full with no toggle, so nothing is ever hidden without a way to reveal it. */
export const previewNeeded = (text: string): boolean => previewText(text) !== (text ?? "");
