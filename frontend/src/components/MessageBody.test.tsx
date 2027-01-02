// @vitest-environment jsdom
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { afterEach, describe, expect, it } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import MessageBody from "./MessageBody";
import { BOT_INBOX_LIMIT, PREVIEW_LINES, previewNeeded, previewText } from "../lib/messagePreview";

let root: Root;
let el: HTMLDivElement;

function mount(text: string, label?: React.ReactNode) {
  el = document.createElement("div");
  document.body.appendChild(el);
  root = createRoot(el);
  act(() => { root.render(<MessageBody text={text} label={label} />); });
  return el;
}
const toggle = (): HTMLButtonElement => {
  const b = el.querySelector("button");
  if (!b) throw new Error("no expand toggle");
  return b as HTMLButtonElement;
};

afterEach(() => { act(() => root?.unmount()); el?.remove(); });

describe("messagePreview", () => {
  it("exposes the same cap the backend enforces", () => {
    expect(BOT_INBOX_LIMIT).toBe(100);
  });

  it("keeps a short body whole, with nothing to reveal", () => {
    const short = "one\ntwo";
    expect(previewText(short)).toBe(short);
    expect(previewNeeded(short)).toBe(false);
  });

  it("cuts a body at the preview line count and knows there is more", () => {
    const long = Array.from({ length: PREVIEW_LINES + 4 }, (_, i) => `line ${i}`).join("\n");
    expect(previewNeeded(long)).toBe(true);
    expect(previewText(long).split("\n")).toHaveLength(PREVIEW_LINES);
  });

  it("clips a single very long line, so one paragraph can't blow past the clamp", () => {
    const oneLine = "x".repeat(5_000);
    expect(previewNeeded(oneLine)).toBe(true);
    expect(previewText(oneLine).length).toBeLessThan(oneLine.length);
  });
});

describe("MessageBody", () => {
  it("renders a long body clamped, with a real button that reveals the rest and restores it", () => {
    const body = Array.from({ length: 12 }, (_, i) => `message line ${i}`).join("\n");
    mount(body);
    const btn = toggle();
    expect(btn.tagName).toBe("BUTTON");
    expect(btn.getAttribute("aria-expanded")).toBe("false");
    // Collapsed: the tail is hidden and the control announces there is more.
    expect(el.textContent).not.toContain("message line 11");
    expect(btn.textContent).toContain("Show more");
    const controls = btn.getAttribute("aria-controls");
    expect(controls && el.querySelector(`#${controls}`)).toBeTruthy();
    act(() => { btn.click(); });
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
    expect(el.textContent).toContain("message line 11");     // the full body is revealed
    expect(toggle().textContent).toContain("Show less");
    act(() => { toggle().click(); });                        // collapsing restores the clamp
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    expect(el.textContent).not.toContain("message line 11");
  });

  it("offers no toggle and shows the whole body when nothing is hidden", () => {
    mount("just one short line");
    expect(el.querySelector("button")).toBeNull();
    expect(el.textContent).toContain("just one short line");
  });

  it("escapes the body — a hostile message can't inject markup", () => {
    const hostile = "<img src=x onerror=alert(1)>".repeat(50);
    mount(hostile);
    expect(el.querySelector("img")).toBeNull();              // rendered as text, not parsed as HTML
    expect(el.textContent).toContain("<img src=x onerror=alert(1)>");
  });

  it("keeps the sender label with the collapsed preview", () => {
    mount("a\nb\nc\nd\ne", <span>Eng </span>);
    expect(el.textContent).toContain("Eng");
  });
});
