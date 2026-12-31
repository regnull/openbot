/**
 * The one size every status dot shares.
 *
 * Thread status dots and bot activity dots are the same visual species — a small
 * colour-coded disc that echoes a state already spelled out in words nearby. So
 * they must measure the same: 8px, never shrink, round. Colour and pulse are the
 * per-component concern (see `lib/threadStatus.ts` for the thread palette); the
 * *geometry* lives here once so the two families cannot drift apart.
 *
 * `h-2 w-2` is the reference: the thread dot in the sidebar/thread list. If this
 * changes, both dots change together.
 */
export const STATUS_DOT_BASE = "h-2 w-2 shrink-0 rounded-full";
