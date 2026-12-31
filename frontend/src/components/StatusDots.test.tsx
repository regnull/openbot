// @vitest-environment jsdom
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { describe, expect, it } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import ThreadStatusDot from "./ThreadStatusDot";
import BotActivityIndicator from "./BotActivityIndicator";
import { STATUS_DOT_BASE } from "../lib/statusDot";

function render(el: React.ReactNode): HTMLElement {
  const container = document.createElement("div");
  document.body.appendChild(container);
  act(() => { createRoot(container).render(el); });
  return container;
}

/** The class tokens that make up a dot's geometry, sorted for a stable comparison. */
const geometry = (el: HTMLElement) =>
  el.className.split(/\s+/).filter((c) => /^(h-|w-|shrink|rounded-full)/.test(c)).sort();

describe("status dot sizing", () => {
  it("renders the bot activity dot at the same size as the thread status dot", () => {
    const thread = render(<ThreadStatusDot thread={{}} />).firstChild as HTMLElement;
    const bot = render(<BotActivityIndicator active />).firstChild!.firstChild as HTMLElement;

    // Both draw from the one shared token...
    expect(STATUS_DOT_BASE).toBe("h-2 w-2 shrink-0 rounded-full");
    // ...and neither overrides it, so the discs measure the same (8px).
    expect(bot.className).toContain("h-2");
    expect(bot.className).toContain("w-2");
    expect(geometry(bot)).toEqual(geometry(thread));
  });

  it("keeps the bot dot's colour/state semantics and its title label", () => {
    const active = render(<BotActivityIndicator active />).firstChild as HTMLElement;
    const idle = render(<BotActivityIndicator active={false} />).firstChild as HTMLElement;

    // state logic unchanged: active pulses green, idle is a plain hairline disc
    expect((active.firstChild as HTMLElement).className).toContain("live-dot");
    expect((active.firstChild as HTMLElement).className).toContain("bg-ok");
    expect((idle.firstChild as HTMLElement).className).not.toContain("live-dot");
    expect((idle.firstChild as HTMLElement).className).toContain("bg-line-strong");

    // the state is still said in words, not only in colour
    expect(active.getAttribute("title")).toBe("Active");
    expect(idle.getAttribute("title")).toBe("Idle");
  });
});
