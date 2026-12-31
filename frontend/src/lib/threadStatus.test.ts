import { describe, expect, it } from "vitest";
import { THREAD_STATUS_DOT, THREAD_STATUS_LABEL, threadStatus } from "./threadStatus";

describe("threadStatus", () => {
  it("is running when a live run is processing the thread", () => {
    expect(threadStatus({ active: true, waiting: false, cron_active: false })).toBe("running");
  });

  it("is waiting when a bot here has queued mail but nothing runs here", () => {
    expect(threadStatus({ active: false, waiting: true, cron_active: false })).toBe("waiting");
  });

  it("is cron when only a live scheduled message will post here", () => {
    expect(threadStatus({ active: false, waiting: false, cron_active: true })).toBe("cron");
  });

  it("is done when nothing is running, waiting or scheduled", () => {
    expect(threadStatus({ active: false, waiting: false, cron_active: false })).toBe("done");
  });

  it("prefers running over waiting over cron", () => {
    expect(threadStatus({ active: true, waiting: true, cron_active: true })).toBe("running");
    expect(threadStatus({ active: false, waiting: true, cron_active: true })).toBe("waiting");
  });

  it("treats missing signals as done, so an older backend degrades cleanly", () => {
    expect(threadStatus({})).toBe("done");
    expect(threadStatus({ active: undefined, waiting: undefined, cron_active: undefined })).toBe("done");
  });

  it("only a strict true counts: a non-boolean truthy value is not a signal", () => {
    // The backend sends booleans; anything else means "unknown", which must not fake a live state.
    expect(threadStatus({ active: 1 as unknown as boolean })).toBe("done");
  });

  it("labels every state in words and gives each a distinct dot colour", () => {
    expect(THREAD_STATUS_LABEL).toEqual({ running: "Running", waiting: "Waiting", cron: "Cron active", done: "Done" });
    const dots = Object.values(THREAD_STATUS_DOT);
    expect(new Set(dots).size).toBe(4); // no two states share a colour
    expect(THREAD_STATUS_DOT.running).toContain("live-dot"); // running pulses
  });
});
