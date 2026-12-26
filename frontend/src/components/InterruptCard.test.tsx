// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Api } from "../api/client";
import type { Interrupt, Run } from "../api/types";
import InterruptCard from "./InterruptCard";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const run = (interrupt: Interrupt) => ({ id: "r1", actor_id: "b1", thread_id: "t1", status: "waiting_human", interrupt } as Run);
let el: HTMLElement;
let root: Root;
const show = (r: Run) => act(async () => { root.render(<QueryClientProvider client={new QueryClient()}><InterruptCard run={r} botName="QA" /></QueryClientProvider>); });
const input = () => el.querySelector<HTMLInputElement>("input");
const submit = async (value: string) => {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input(), value);
    input()!.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { el.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
};

beforeEach(() => { el = document.body.appendChild(document.createElement("div")); root = createRoot(el); });
afterEach(() => { act(() => root.unmount()); el.remove(); vi.restoreAllMocks(); });

it("replaces the answer box once the answer is accepted, and brings it back for the next question", async () => {
  const resume = vi.spyOn(Api, "resumeRun").mockResolvedValue({} as Run);
  await show(run({ id: "i1", kind: "question", question: "Merge?" }));
  await submit("yes");
  expect(resume).toHaveBeenCalledWith("r1", { answer: "yes", interrupt_id: "i1" });
  expect(input()).toBeNull();
  expect(el.textContent).toContain("Answer sent. QA will continue when ready.");

  await show(run({ kind: "question", question: "Merge?", answered: true }));
  expect(input()).toBeNull();

  await show(run({ kind: "question", question: "Delete the branch?" }));
  expect(input()!.value).toBe("");
});

it("keeps the box and shows the error when the answer is not accepted", async () => {
  vi.spyOn(Api, "resumeRun").mockRejectedValue(new Error("offline"));
  await show(run({ kind: "question", question: "Merge?" }));
  await submit("yes");
  expect(input()!.value).toBe("yes");
  expect(el.textContent).toContain("offline");
});

it("hides the approval controls of an answered approval", async () => {
  await show(run({ kind: "approval", actions: [{ name: "run_shell", args: {} }], answered: true }));
  expect(el.querySelector("button")).toBeNull();
  expect(el.textContent).toContain("Answer sent.");
});
