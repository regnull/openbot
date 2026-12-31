// @vitest-environment jsdom
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { describe, expect, it } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import ThreadStatusDot from "./ThreadStatusDot";

function render(props: { active?: boolean; waiting?: boolean; cron_active?: boolean }) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(<ThreadStatusDot thread={props} />));
  const dot = container.querySelector("[role='img']") as HTMLElement;
  return { container, root, dot };
}

describe("ThreadStatusDot", () => {
  const cases = [
    { props: { active: true }, status: "running", label: "Running" },
    { props: { waiting: true }, status: "waiting", label: "Waiting" },
    { props: { cron_active: true }, status: "cron", label: "Cron active" },
    { props: {}, status: "done", label: "Done" },
  ] as const;

  for (const { props, status, label } of cases) {
    it(`renders the ${status} dot with a ${label} label`, () => {
      const { container, root, dot } = render(props);
      try {
        expect(dot.dataset.status).toBe(status);
        // The state is in words, not only in colour.
        expect(dot.getAttribute("aria-label")).toBe(label);
        expect(dot.getAttribute("title")).toBe(label);
      } finally {
        act(() => root.unmount());
        container.remove();
      }
    });
  }

  it("pulses only when running", () => {
    const running = render({ active: true });
    const done = render({});
    try {
      expect(running.dot.className).toContain("live-dot");
      expect(done.dot.className).not.toContain("live-dot");
    } finally {
      act(() => running.root.unmount());
      act(() => done.root.unmount());
      running.container.remove();
      done.container.remove();
    }
  });
});
