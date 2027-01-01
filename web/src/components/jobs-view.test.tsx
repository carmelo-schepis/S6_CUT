import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Clip, Job } from "../types";
import { JobsView, groupByDay } from "./jobs-view";

vi.mock("../api", async (original) => ({ ...await original<typeof import("../api")>(), listVideoOnlyDownloads: vi.fn().mockResolvedValue([]) }));

const job = (id: string, updatedAt: string) => ({ id, updatedAt }) as unknown as Job;

describe("groupByDay", () => {
  it("groups jobs under Today, Yesterday and dated headings in list order", () => {
    const now = new Date(2026, 9, 17, 12, 0, 0);
    const groups = groupByDay([
      job("a", new Date(2026, 9, 17, 9).toISOString()),
      job("b", new Date(2026, 9, 17, 1).toISOString()),
      job("c", new Date(2026, 9, 16, 22).toISOString()),
      job("d", new Date(2026, 9, 12, 8).toISOString()),
    ], now);
    expect(groups.map(([day, jobs]) => [day, jobs.map((item) => item.id)])).toEqual([
      ["Today", ["a", "b"]],
      ["Yesterday", ["c"]],
      [new Date(2026, 9, 12).toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" }), ["d"]],
    ]);
  });
});

describe("a job's row", () => {
  afterEach(cleanup);
  const clip = (index: number, start: number, end: number, state: Clip["state"]) => ({ id: `c${index}`, index, start, end, duration: end - start, state, thumbnailUrl: null }) as unknown as Clip;
  const row = (over: Partial<Job>, name = "Lagrange points") => {
    const value = { id: "j1", projectId: "p1", mode: "clip", state: "complete", stageLabel: "2 clips ready", progress: 100, style: "educational", warnings: [], error: null, downloadProgress: null, sourceDurationSeconds: 100, clips: [clip(1, 10, 30, "complete"), clip(2, 60, 80, "failed")], steps: [], updatedAt: new Date().toISOString(), ...over } as unknown as Job;
    render(<JobsView jobs={[value]} projects={name ? [{ id: "p1", name }] : []} onOpenProject={() => {}} onRefresh={async () => {}} />);
    return within(document.querySelector<HTMLElement>(".job-card")!);
  };

  it("leads with the project's name and keeps the stage beside it", () => {
    const card = row({ state: "active", stageLabel: "Rendering clip 2 of 2" });
    expect(card.getByText("Lagrange points").tagName).toBe("STRONG");
    expect(card.getByText(/Rendering clip 2 of 2 · .* · 1 of 2 clips ready/)).toBeTruthy();
  });

  it("says how many outputs a finished run has, once", () => {
    const card = row({ stageLabel: "1 fast cut ready" });
    expect(card.getByText(/ · 1 output ready$/)).toBeTruthy();
    expect(card.queryByText(/fast cut ready/)).toBeNull();
  });

  it("still gives the count when the label is about something else", () => {
    expect(row({ stageLabel: "Reviewed captions ready" }).getByText(/^Reviewed captions ready · .* · 1 output ready$/)).toBeTruthy();
  });

  it("falls back to the stage when the project is gone", () => {
    expect(row({}, "").getByText("2 clips ready").tagName).toBe("STRONG");
  });

  it("names pause controls with their project when multiple jobs are active", () => {
    const active = (id: string, projectId: string) => ({
      id, projectId, mode: "clip", state: "active", stageLabel: "Rendering", progress: 20,
      style: "educational", warnings: [], error: null, downloadProgress: null,
      sourceDurationSeconds: 100, clips: [], steps: [], updatedAt: new Date().toISOString(),
    }) as unknown as Job;
    render(<JobsView jobs={[active("j1", "p1"), active("j2", "p2")]}
      projects={[{ id: "p1", name: "First film" }, { id: "p2", name: "Second film" }]}
      onOpenProject={() => {}} onRefresh={async () => {}} />);
    expect(screen.getByRole("button", { name: "Pause job: First film" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pause job: Second film" })).toBeInTheDocument();
  });

  it("draws each cut where it sits in the recording, a failed one on top", () => {
    const card = row({});
    const strip = card.getByRole("img", { name: "2 cuts from 1:40 of recording" });
    expect(strip.querySelector(".complete")?.getAttribute("d")).toBe("M10.00 0h20.00v1h-20.00z");
    expect(strip.querySelector(".failed")?.getAttribute("d")).toBe("M60.00 0h20.00v1h-20.00z");
    expect(strip.lastElementChild?.getAttribute("class")).toBe("failed");
  });

  it("says why a job stopped before anything else, and leaves out routine notes", () => {
    const card = row({ state: "failed", stageLabel: "Project failed", clips: [], error: "No speech was detected.", warnings: ["Reused a validated local transcript cache entry.", "Source is 608×1080."] });
    expect(card.getByText("No speech was detected. (+1 more)")).toBeTruthy();
    expect(screen.queryByText(/Reused a validated/)).toBeNull();
    expect(screen.queryByRole("img", { name: /of recording/ })).toBeNull();
  });
});
