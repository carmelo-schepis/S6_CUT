import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProcessingStep } from "../types";
import { ProcessChecklist } from "./process-checklist";

const pending: ProcessingStep = { id: "s1", label: "Source received", status: "pending" };
const active: ProcessingStep = { id: "s2", label: "Clips rendered", status: "active", startedAt: "2026-08-13T00:00:00Z", currentItem: 3, totalItems: 5, detail: "Rendering output 3" };
const complete: ProcessingStep = { id: "s3", label: "Speech transcribed", status: "complete", completedAt: "2026-08-13T00:01:00Z" };
const skipped: ProcessingStep = { id: "s4", label: "AI planning completed", status: "skipped", detail: "No connected provider; used local planning" };
const failed: ProcessingStep = { id: "s5", label: "OpenRouter planning", status: "failed", detail: "Provider request failed [redacted]" };

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-08-13T00:00:00Z"));
});

afterEach(() => {
  vi.useRealTimers();
});

// ---------------------------------------------------------------
describe("ProcessChecklist – structure & semantics", () => {
  it("renders an ordered list with an accessible label", () => {
    render(<ProcessChecklist steps={[pending, complete]} />);
    expect(screen.getByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
  });

  it("returns null when steps is empty", () => {
    const { container } = render(<ProcessChecklist steps={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders the hook_text processing step label supplied by the engine", () => {
    const hookText: ProcessingStep = { id: "hook_text", label: "Hook text written", status: "active" };
    render(<ProcessChecklist steps={[hookText]} />);
    expect(screen.getByTestId("progress-step-hook_text")).toHaveAttribute("data-step-id", "hook_text");
    expect(screen.getByText("Hook text written")).toBeInTheDocument();
  });

  it("renders steps in API-reported order", () => {
    render(<ProcessChecklist steps={[complete, pending, active]} />);
    const items = screen.getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("Speech transcribed");
    expect(items[1]).toHaveTextContent("Source received");
    expect(items[2]).toHaveTextContent("Clips rendered");
  });

  it("includes a step count and semantic heading in the panel", () => {
    render(<ProcessChecklist steps={[pending, active, complete]} />);
    expect(screen.getByRole("heading", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByText("3 steps")).toBeInTheDocument();
  });

  it("keeps the current step identifiable without changing API order", () => {
    render(<ProcessChecklist steps={[complete, active, pending]} />);
    const items = screen.getAllByRole("listitem");
    expect(items[0]).not.toHaveAttribute("aria-current");
    expect(items[1]).toHaveAttribute("aria-current", "step");
    expect(items[1]).toHaveTextContent("In progress");
    expect(items[2]).toHaveTextContent("Pending");
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – checkmark only for complete", () => {
  it("shows a check icon only for the complete step", () => {
    render(<ProcessChecklist steps={[pending, active, complete, skipped, failed]} />);
    const items = screen.getAllByRole("listitem");
    // pending
    expect(items[0].querySelector('[data-step-icon="pending"]')).toBeInTheDocument();
    expect(items[0].querySelector('[data-step-icon="complete"]')).toBeNull();
    // active
    expect(items[1].querySelector('[data-step-icon="active"]')).toBeInTheDocument();
    expect(items[1].querySelector('[data-step-icon="complete"]')).toBeNull();
    // complete
    expect(items[2].querySelector('[data-step-icon="complete"]')).toBeInTheDocument();
    // skipped
    expect(items[3].querySelector('[data-step-icon="skipped"]')).toBeInTheDocument();
    expect(items[3].querySelector('[data-step-icon="complete"]')).toBeNull();
    // failed — checks for any icon svg and no checkmark
    expect(items[4].querySelector('[data-step-icon="failed"]')).toBeInTheDocument();
    expect(items[4].querySelector('[data-step-icon="complete"]')).toBeNull();
  });

  it("never infers completion from a full item count when status is still active", () => {
    const fullItems: ProcessingStep = {
      id: "r", label: "Clips rendered", status: "active",
      currentItem: 5, totalItems: 5, startedAt: "2026-08-13T00:00:00Z",
    };
    render(<ProcessChecklist steps={[fullItems]} />);
    const row = screen.getByRole("listitem");
    expect(row.querySelector('[data-step-icon="complete"]')).toBeNull();
    expect(row.querySelector('[data-step-icon="active"]')).toBeInTheDocument();
    expect(screen.getByText("5 of 5")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – one drawing per step and one-shot motion", () => {
  it("draws each state as one ring at cx=8 cy=8 r=7, with no mark on pending", () => {
    render(<ProcessChecklist steps={[pending, active, complete, skipped, failed]} />);
    for (const item of screen.getAllByRole("listitem")) {
      const rings = item.querySelectorAll(".step-ring");
      expect(rings).toHaveLength(1);
      expect(rings[0]).toHaveAttribute("cx", "8");
      expect(rings[0]).toHaveAttribute("cy", "8");
      expect(rings[0]).toHaveAttribute("r", "7");
    }
    expect(screen.getAllByRole("listitem")[0].querySelector(".step-mark")).toBeNull();
  });

  it("plays the complete tick once when it arrives live, and never on mount", () => {
    const live: ProcessingStep = { id: "live", label: "Clips rendered", status: "active", startedAt: "2026-08-13T00:00:00Z" };
    const { container, rerender } = render(<ProcessChecklist steps={[live]} />);
    expect(container.querySelector(".checkmark-new")).toBeNull();
    rerender(<ProcessChecklist steps={[{ ...live, status: "complete", completedAt: "2026-08-13T00:01:00Z" }]} />);
    expect(container.querySelector(".checkmark-new")).toBeInTheDocument();
  });

  it("settles a skipped or failed step in once when it arrives live, and never on mount", () => {
    const live: ProcessingStep = { id: "live", label: "OpenRouter planning", status: "active", startedAt: "2026-08-13T00:00:00Z" };
    const mounted = render(<ProcessChecklist steps={[failed]} />);
    expect(mounted.container.querySelector(".settle-new")).toBeNull();
    mounted.unmount();
    const { container, rerender } = render(<ProcessChecklist steps={[live]} />);
    rerender(<ProcessChecklist steps={[{ ...live, status: "failed", detail: "Provider request failed [redacted]" }]} />);
    expect(container.querySelector(".settle-new")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – active elapsed & item progress", () => {
  it("shows X of Y and elapsed derived from startedAt", () => {
    render(<ProcessChecklist steps={[active]} />);
    expect(screen.getByText("3 of 5")).toBeInTheDocument();
    expect(screen.getByText(/Elapsed 0:00/)).toBeInTheDocument();
  });

  it("ticks elapsed time with fake timers when active step has startedAt", () => {
    render(<ProcessChecklist steps={[active]} />);
    expect(screen.getByText(/Elapsed 0:00/)).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(5_000));
    expect(screen.getByText(/Elapsed 0:05/)).toBeInTheDocument();
  });

  it("does not show elapsed when startedAt is missing", () => {
    const noStart: ProcessingStep = { id: "a", label: "Cut points planned", status: "active" };
    render(<ProcessChecklist steps={[noStart]} />);
    expect(screen.queryByText(/Elapsed/)).not.toBeInTheDocument();
  });

  it("does not show item progress when totalItems is null", () => {
    const noItems: ProcessingStep = { id: "a", label: "Cut points planned", status: "active", startedAt: "2026-08-13T00:00:00Z" };
    render(<ProcessChecklist steps={[noItems]} />);
    expect(screen.queryByText("of")).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – paused state", () => {
  it("labels the active row Paused when jobState is paused", () => {
    render(<ProcessChecklist steps={[active]} jobState="paused" />);
    const row = screen.getByRole("listitem");
    expect(row).toHaveTextContent("Clips rendered");
    expect(row).toHaveTextContent("Paused");
    expect(row.querySelector('[data-step-icon="complete"]')).toBeNull();
  });

  it("does not tick elapsed when paused", () => {
    render(<ProcessChecklist steps={[active]} jobState="paused" />);
    expect(screen.getByText("Paused")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(10_000));
    expect(screen.queryByText(/Elapsed/)).not.toBeInTheDocument();
  });

  it("shows active row status without inference when paused", () => {
    const pausedNoStart: ProcessingStep = { id: "a", label: "Cut points planned", status: "active" };
    render(<ProcessChecklist steps={[pausedNoStart]} jobState="paused" />);
    expect(screen.getByText("Paused")).toBeInTheDocument();
    expect(screen.getByRole("listitem").querySelector('[data-step-icon="paused"]')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – skipped & failed detail", () => {
  it("shows visible status labels and explanation detail for skipped and failed steps", () => {
    render(<ProcessChecklist steps={[skipped, failed]} />);
    expect(screen.getByText("Skipped")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("No connected provider; used local planning")).toBeInTheDocument();
    expect(screen.getByText("Provider request failed [redacted]")).toHaveAttribute("title", "Provider request failed [redacted]");
  });

  it("shows active detail alongside elapsed", () => {
    render(<ProcessChecklist steps={[active]} />);
    expect(screen.getByText(/Rendering output 3/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – compact mode", () => {
  it("applies the compact class when compact prop is true", () => {
    const { container } = render(<ProcessChecklist steps={[complete, skipped]} compact jobState="complete" />);
    expect(container.querySelector(".checklist-panel")).toHaveClass("compact");
    expect(screen.getByTestId("progress-step-list")).toHaveAttribute("aria-label", "Short creation progress");
  });

  it("leaves out an item count the step's detail already states, and still announces it", () => {
    const transcribing: ProcessingStep = { id: "transcribe", label: "Music words timed", status: "active", startedAt: "2026-08-13T00:00:00Z", currentItem: 575, totalItems: 1162, detail: "Transcribing music — 575s of 1161s" };
    const { rerender } = render(<ProcessChecklist steps={[transcribing]} compact />);
    expect(screen.getByText("Transcribing music — 575s of 1161s")).toBeInTheDocument();
    expect(screen.queryByText("575 of 1162")).toBeNull();
    // A count the detail does not state stays, and the desktop keeps every count.
    rerender(<ProcessChecklist steps={[active]} compact />);
    expect(screen.getByText("3 of 5")).toBeInTheDocument();
    rerender(<ProcessChecklist steps={[transcribing]} />);
    expect(screen.getByText("575 of 1162")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – finished run", () => {
// ---------------------------------------------------------------
  it("folds a finished run to one line and reopens the steps on request", () => {
    vi.useRealTimers();
    render(<ProcessChecklist steps={[complete, skipped]} jobState="complete" />);
    expect(screen.getByText("1 of 2 complete")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Short creation progress" })).not.toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "Show steps" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    act(() => { toggle.click(); });
    expect(screen.getByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide steps" })).toHaveAttribute("aria-expanded", "true");
  });

  it("keeps every step visible while work is still running", () => {
    render(<ProcessChecklist steps={[complete, active]} jobState="active" />);
    expect(screen.getByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /steps$/ })).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – collapsible, summary and quiet (Workspace)", () => {
  const runningSteps = [complete, active, pending];

  it("is closed by default while running and the toggle opens and closes it", () => {
    vi.useRealTimers();
    render(<ProcessChecklist steps={runningSteps} jobState="active" collapsible />);
    expect(screen.queryByRole("list", { name: "Short creation progress" })).not.toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "Show steps" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-controls", screen.getByTestId("progress-step-list").id);
    act(() => { toggle.click(); });
    expect(screen.getByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide steps" })).toHaveAttribute("aria-expanded", "true");
    act(() => { screen.getByRole("button", { name: "Hide steps" }).click(); });
    expect(screen.queryByRole("list", { name: "Short creation progress" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show steps" })).toHaveAttribute("aria-expanded", "false");
  });

  it("opens by default when a step failed, and the user's choice then wins", () => {
    vi.useRealTimers();
    render(<ProcessChecklist steps={[complete, failed]} jobState="failed" collapsible />);
    expect(screen.getByRole("list", { name: "Short creation progress" })).toBeInTheDocument();
    expect(screen.getByText("Provider request failed [redacted]")).toBeInTheDocument();
    act(() => { screen.getByRole("button", { name: "Hide steps" }).click(); });
    expect(screen.queryByRole("list", { name: "Short creation progress" })).not.toBeInTheDocument();
  });

  it("renders the summary in the heading row and keeps the h2 as the region's name", () => {
    render(<ProcessChecklist steps={runningSteps} jobState="active" collapsible summary={<div className="job-strip">Rendering clips 19%</div>} />);
    const region = screen.getByRole("region", { name: "Short creation progress" });
    expect(region).toContainElement(screen.getByText("Rendering clips 19%"));
    const heading = screen.getByRole("heading", { name: "Short creation progress" });
    expect(heading).toHaveClass("sr-only");
  });

  it("keeps the visible heading when no summary is given", () => {
    render(<ProcessChecklist steps={runningSteps} jobState="active" collapsible />);
    expect(screen.getByRole("heading", { name: "Short creation progress" })).not.toHaveClass("sr-only");
  });

  it("counts the active step as Step i of M, and keeps the finished wording", () => {
    const { rerender } = render(<ProcessChecklist steps={runningSteps} jobState="active" collapsible />);
    expect(screen.getByText("Step 2 of 3")).toBeInTheDocument();
    rerender(<ProcessChecklist steps={[complete, skipped]} jobState="complete" collapsible />);
    expect(screen.getByText("1 of 2 complete")).toBeInTheDocument();
    rerender(<ProcessChecklist steps={[complete, pending]} jobState="active" collapsible />);
    expect(screen.getByText("2 steps")).toBeInTheDocument();
  });

  it("does not use the Step i of M wording unless collapsible", () => {
    render(<ProcessChecklist steps={runningSteps} jobState="active" />);
    expect(screen.getByText("3 steps")).toBeInTheDocument();
    expect(screen.queryByText(/^Step \d+ of/)).not.toBeInTheDocument();
  });

  it("quiet drops the active row's detail and its x of y, but keeps elapsed and status", () => {
    const completeWithItems: ProcessingStep = { ...complete, currentItem: 4, totalItems: 4 };
    render(<ProcessChecklist steps={[completeWithItems, active]} jobState="active" quiet />);
    const row = screen.getByTestId("progress-step-s2");
    expect(row).toHaveTextContent("In progress");
    expect(row).toHaveTextContent(/Elapsed 0:00/);
    expect(row).not.toHaveTextContent("Rendering output 3");
    expect(row).not.toHaveTextContent("3 of 5");
    expect(screen.getByTestId("progress-step-s3")).not.toHaveTextContent("4 of 4");
  });

  it("quiet keeps skipped and failed detail", () => {
    render(<ProcessChecklist steps={[skipped, failed]} jobState="failed" quiet />);
    expect(screen.getByText("No connected provider; used local planning")).toBeInTheDocument();
    expect(screen.getByText("Provider request failed [redacted]")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – accessibility", () => {
  it("has exactly one aria-live polite region for transitions", () => {
    render(<ProcessChecklist steps={[pending, active]} />);
    const live = document.querySelector(".checklist-live");
    expect(live).toHaveAttribute("aria-live", "polite");
    expect(live).toHaveAttribute("role", "status");
    expect(document.querySelectorAll('[aria-live="polite"]')).toHaveLength(1);
  });

  it("hides decorative icons from assistive technology", () => {
    const { container } = render(<ProcessChecklist steps={[pending, active, complete, skipped, failed]} />);
    const icons = container.querySelectorAll(".checklist-icon");
    icons.forEach((icon) => expect(icon).toHaveAttribute("aria-hidden", "true"));
  });

  it("does not announce on initial mount", () => {
    render(<ProcessChecklist steps={[pending]} />);
    const live = document.querySelector(".checklist-live");
    expect(live).toHaveTextContent("");
  });

  it("announces a transition to complete in the polite region", () => {
    const { rerender } = render(<ProcessChecklist steps={[pending]} jobState="active" />);
    const live = document.querySelector(".checklist-live")!;
    expect(live.textContent).toBe("");
    rerender(<ProcessChecklist steps={[{ ...pending, status: "complete", completedAt: "2026-08-13T00:00:30Z" }]} jobState="active" />);
    expect(live.textContent).toBe("Source received");
  });

  it("announces item progress on active step change", () => {
    const base: ProcessingStep = { id: "transcribe", label: "Audio transcribed", status: "active", currentItem: 2, totalItems: 5, startedAt: "2026-08-13T00:00:00Z" };
    const { rerender } = render(<ProcessChecklist steps={[base]} />);
    const live = document.querySelector(".checklist-live")!;
    expect(live.textContent).toBe("");
    rerender(<ProcessChecklist steps={[{ ...base, currentItem: 3 }]} />);
    expect(live.textContent).toBe("Audio transcribed 3 of 5");
  });

  it("announces processing paused and resumed", () => {
    const { rerender } = render(<ProcessChecklist steps={[active]} jobState="active" />);
    const live = document.querySelector(".checklist-live")!;
    expect(live.textContent).toBe("");
    rerender(<ProcessChecklist steps={[active]} jobState="paused" />);
    expect(live.textContent).toBe("Processing paused");
    rerender(<ProcessChecklist steps={[active]} jobState="active" />);
    expect(live.textContent).toBe("Processing resumed");
  });

  it("announces failed and skipped transitions", () => {
    const { rerender } = render(<ProcessChecklist steps={[pending]} jobState="active" />);
    const live = document.querySelector(".checklist-live")!;
    rerender(<ProcessChecklist steps={[{ ...pending, status: "failed", detail: "Provider error" }]} jobState="active" />);
    expect(live.textContent).toBe("Source received failed");
    rerender(<ProcessChecklist steps={[{ ...pending, status: "skipped", detail: "Not needed" }]} jobState="active" />);
    expect(live.textContent).toBe("Source received skipped");
  });
});

// ---------------------------------------------------------------
describe("ProcessChecklist – reduced-motion CSS", () => {
  it("contains the checklist animation override in the reduced-motion stylesheet", async () => {
    // vitest css:true does not expose app styles via document.styleSheets in jsdom,
    // so we read the source CSS file directly to verify the rule exists.
    const { readFileSync } = await import("fs");
    const { join } = await import("path");
    const css = readFileSync(join(process.cwd(), "web", "src", "styles.css"), "utf-8");
    expect(css).toMatch(/@media\s*\(prefers-reduced-motion\s*:\s*reduce\)/);
    expect(css).toMatch(/checklist.*animation.*none/);
  });
});