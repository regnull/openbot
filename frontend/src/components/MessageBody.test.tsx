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

  it("wants no toggle when all that is hidden is an invisible trailing newline", () => {
    // Real bot replies are joined with "\n\n", so bodies ending in a blank line are common; expanding them
    // would reveal nothing visible, so the toggle must not appear at all.
    expect(previewNeeded("a\nb\nc\n")).toBe(false);
    expect(previewNeeded("a\nb\nc")).toBe(false);
    expect(previewNeeded("a\n\n\n")).toBe(false);
    expect(previewNeeded("a\nb\nc\nd")).toBe(true);        // a genuinely hidden 4th line still toggles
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

  it("offers no toggle for a body whose only hidden content is a trailing blank line", () => {
    // Real bot replies are joined with "\n\n", so a short reply commonly ends in a blank line. The clamp
    // hides that newline, but expanding would reveal nothing visible, so no toggle may appear.
    mount("All done, sir.\n\n");
    expect(el.querySelector("button")).toBeNull();
    expect(el.textContent).toContain("All done, sir.");
    el.remove();

    mount("one\ntwo\nthree\n");          // exactly PREVIEW_LINES visible lines, plus a trailing newline
    expect(el.querySelector("button")).toBeNull();
    expect(el.textContent).toContain("three");
    el.remove();

    mount("one\ntwo\nthree\nfour");      // a genuinely hidden 4th line still gets its toggle
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
  });

  it("gives each row's toggle a distinct accessible name", () => {
    el = document.createElement("div");
    document.body.appendChild(el);
    root = createRoot(el);
    act(() => {
      root.render(
        <>
          <MessageBody text={"one\ntwo\nthree\nfour"} who="Eng" />
          <MessageBody text={"alpha\nbeta\ngamma\ndelta"} who="Reviewer" />
        </>,
      );
    });
    const names = Array.from(el.querySelectorAll("button")).map((b) => b.getAttribute("aria-label"));
    expect(names).toHaveLength(2);
    expect(names[0]).toBe("Show more: Eng");
    expect(names[1]).toBe("Show more: Reviewer");
    expect(new Set(names).size).toBe(2);                 // not a run of identical "Show more" buttons
    act(() => { (el.querySelectorAll("button")[0] as HTMLButtonElement).click(); });
    const first = el.querySelectorAll("button")[0];
    expect(first.getAttribute("aria-label")).toBe("Show less: Eng");   // the name tracks the state
    expect(first.getAttribute("aria-expanded")).toBe("true");
  });
});
