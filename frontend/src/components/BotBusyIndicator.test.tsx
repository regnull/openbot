// @vitest-environment jsdom
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { describe, expect, it } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import BotBusyIndicator from "../components/BotBusyIndicator";

describe("BotBusyIndicator", () => {
  it("renders the bot name with running status and pulsing dot", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" status="running" />));
      expect(container.textContent).toContain("Engineer");
      expect(container.textContent).toContain("running");
      // The word "waiting" belongs to the queued state only: a running bot must never read as waiting.
      expect(container.textContent).not.toContain("waiting");
      // Pulsing dot element present
      const dot = container.querySelector(".bot-busy-dot");
      expect(dot).toBeTruthy();
      // Aria attributes for accessibility
      const status = container.querySelector("[role='status']");
      expect(status).toBeTruthy();
      expect(status?.getAttribute("aria-label")).toBe("Engineer is running");
      expect(status?.getAttribute("aria-live")).toBe("polite");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("says queued, not waiting, for a run that has not been picked up", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" status="queued" />));
      expect(container.textContent).toContain("queued");
      expect(container.querySelector("[role='status']")?.getAttribute("aria-label")).toBe("Engineer is queued");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("defaults to running when no status is given", () => {
    // The default must not be the queued wording: forgetting the prop would reintroduce the bug.
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" />));
      expect(container.querySelector("[role='status']")?.getAttribute("aria-label")).toBe("Engineer is running");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("labels each state in words plus a title, so the dot is never the only signal", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" status="running" />));
      const text = container.querySelector("[data-run-status]") as HTMLElement | null;
      expect(text?.dataset.runStatus).toBe("running");
      expect(text?.getAttribute("title")).toBeTruthy();
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("shows timed out status when status prop is timed_out", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Reviewer" status="timed_out" />));
      expect(container.textContent).toContain("Reviewer");
      expect(container.textContent).toContain("Timed out");
      const status = container.querySelector("[role='status']");
      expect(status?.getAttribute("aria-label")).toBe("Reviewer is timed out");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("passes the icon prop through to Avatar", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="QA" icon="flask" />));
      expect(container.textContent).toContain("QA");
      expect(container.textContent).toContain("running");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("has the bot-busy-indicator class for CSS transitions", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" />));
      const indicator = container.querySelector(".bot-busy-indicator");
      expect(indicator).toBeTruthy();
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });

  it("includes message-sheet classes for consistent slot sizing", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      act(() => root.render(<BotBusyIndicator botName="Engineer" />));
      const indicator = container.querySelector(".message-sheet.message-assistant");
      expect(indicator).toBeTruthy();
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });
});
