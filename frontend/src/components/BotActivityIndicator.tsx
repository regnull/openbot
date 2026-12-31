import { STATUS_DOT_BASE } from "../lib/statusDot";

export default function BotActivityIndicator({ active, showLabel = false }: { active: boolean; showLabel?: boolean }) {
  return (
    <span className="inline-flex shrink-0 items-center gap-1.5" title={active ? "Active" : "Idle"}>
      <span className={`${STATUS_DOT_BASE} ${active ? "live-dot bg-ok" : "bg-line-strong"}`} />
      {showLabel && <span className={`text-[11px] leading-4 ${active ? "text-ok" : "text-faint"}`}>{active ? "active" : "idle"}</span>}
    </span>
  );
}
