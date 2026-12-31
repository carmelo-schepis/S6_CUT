import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { createPlayhead } from "../playhead";
import type { Clip, Job } from "../types";
import { SourceStrip } from "./source-strip";

const clip = (index: number, start: number, end: number, extra: Partial<Clip> = {}) => ({
  id: `clip-${index}`, index, start, end, duration: end - start, state: "complete", openingLine: `Words of cut ${index}`,
  score: null, selected: true, fallbackUsed: false, provenance: [], ...extra,
} as Clip);
const job = (extra: Partial<Job>) => ({ state: "complete", clips: [], sourceDurationSeconds: 600, ...extra } as Job);
const show = (value: Job, props: Partial<Parameters<typeof SourceStrip>[0]> = {}) => {
  const onSelect = vi.fn();
  return { onSelect, ...render(<SourceStrip job={value} outputRatio={9 / 16} selectedClipId={null} playhead={null} onSelect={onSelect} {...props} />) };
};

describe("SourceStrip", () => {
  it("lists every cut in playing order and selects it from its label or its place on the strip", () => {
    const { container, onSelect } = show(job({ clips: [clip(1, 300, 345), clip(2, 60, 90)] }), { selectedClipId: "clip-1" });
    const labels = screen.getAllByRole("button");
    expect(labels.map((label) => label.textContent)).toEqual(["2Words of cut 21:00 to 1:30", "1Words of cut 15:00 to 5:45"]);
    expect(labels.map((label) => label.getAttribute("aria-pressed"))).toEqual(["false", "true"]);
    fireEvent.click(labels[0]);
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ id: "clip-2" }));
    fireEvent.click(container.querySelectorAll(".source-strip-cut")[1]);
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ id: "clip-1" }));
    expect(screen.getByText("10:00")).toBeInTheDocument();
  });

  it("says in words what each unfinished cut is doing", () => {
    show(job({ state: "active", clips: [clip(1, 0, 30), clip(2, 40, 70, { state: "rendering" }), clip(3, 80, 110, { state: "queued" }), clip(4, 120, 150, { state: "failed" })] }));
    expect(screen.getAllByRole("button").map((label) => label.querySelector("em")?.textContent ?? null)).toEqual([null, "Rendering", "Waiting", "Failed"]);
  });

  it("shows only the picture of a still, without the bars beside it", () => {
    const { container } = show(job({ clips: [clip(1, 0, 30, { thumbnailUrl: "/signed/still.jpg" }), clip(2, 40, 70)] }), { outputRatio: 0.8 });
    const [still, ...others] = container.querySelectorAll(".source-strip-cut image");
    expect(others).toHaveLength(0);
    expect(still).toHaveAttribute("href", "/signed/still.jpg");
    // The picture is cropped to the output's shape before it covers its cut.
    expect(still).toHaveAttribute("width", "0.8");
    expect(still).toHaveAttribute("preserveAspectRatio", "xMidYMid slice");
    expect(still.closest("svg")).toHaveAttribute("viewBox", "0 0 0.8 1");
  });

  it("lights each cut's true length on the line, however wide its picture is", () => {
    const { container } = show(job({ clips: [clip(1, 0, 6), clip(2, 300, 480)] }));
    const spans = [...container.querySelectorAll<HTMLElement>(".source-strip-span")];
    expect(spans.map((span) => [span.style.left, span.style.width])).toEqual([["0%", "1%"], ["50%", "30%"]]);
  });

  it("repeats whole stills for a long cut, and leaves a missing one out", () => {
    const { container } = show(job({ clips: [clip(1, 0, 300, { thumbnailUrl: "/signed/still.jpg" })] }));
    // Half of a 300px line at 54px a still.
    expect(container.querySelectorAll(".source-strip-cut image")).toHaveLength(3);
    fireEvent.error(container.querySelector(".source-strip-cut image")!);
    expect(container.querySelector(".source-strip-cut image")).toBeNull();
  });

  it("marks where the preview is playing", () => {
    const playhead = createPlayhead();
    const { container } = show(job({ clips: [clip(1, 120, 180)] }), { playhead, selectedClipId: "clip-1" });
    const mark = () => container.querySelector<HTMLElement>(".source-strip-playhead")!.style.left;
    expect(mark()).toBe("20%");
    act(() => playhead.move(30));
    expect(mark()).toBe("25%");
  });

  it("turns a long run into a list that keeps the whole recording in view", () => {
    const clips = Array.from({ length: 12 }, (_, index) => clip(index + 1, index * 40, index * 40 + 30, { thumbnailUrl: "/signed/still.jpg" }));
    const { container, rerender } = show(job({ clips: clips.slice(1) }));
    expect(container.querySelectorAll(".source-strip-cut image")).toHaveLength(11);
    rerender(<SourceStrip job={job({ clips })} outputRatio={9 / 16} selectedClipId="clip-12" playhead={createPlayhead()} onSelect={vi.fn()} />);
    expect(container.querySelector(".source-strip")).toHaveClass("listed");
    expect(screen.getAllByRole("button")).toHaveLength(12);
    expect(container.querySelectorAll(".source-strip-cut")).toHaveLength(12);
    expect(container.querySelector("image, .source-strip-span")).toBeNull();
    expect(container.querySelector(".source-strip-playhead")).not.toBeNull();
  });

  it("keeps every row of a very long run in the page, and picks a cut by its moment on the line", () => {
    const clips = Array.from({ length: 500 }, (_, index) => clip(index + 1, index * 10, index * 10 + 8));
    const { container, onSelect } = show(job({ clips, sourceDurationSeconds: 5000 }));
    expect(screen.getAllByRole("button")).toHaveLength(500);
    const line = container.querySelector<HTMLElement>(".source-strip-line")!;
    line.getBoundingClientRect = () => ({ left: 100, width: 250 } as DOMRect);
    // Half a pixel per cut: 250px from the left is the middle of the recording.
    fireEvent.click(line, { clientX: 100 + 125.1 });
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ id: "clip-251" }));
  });

  it("shows how much of the recording has been heard before any cut exists", () => {
    const { container, rerender } = show(job({ state: "active", transcriptionProcessedSeconds: 150 }));
    expect(screen.getByText("Heard 2:30 of 10:00")).toBeInTheDocument();
    expect(container.querySelector<HTMLElement>(".source-strip-heard")!.style.width).toBe("25%");
    rerender(<SourceStrip job={job({ state: "active" })} outputRatio={9 / 16} selectedClipId={null} playhead={null} onSelect={vi.fn()} />);
    expect(screen.getByText("Cuts appear here as soon as they are chosen.")).toBeInTheDocument();
    rerender(<SourceStrip job={job({ transcriptionProcessedSeconds: 600 })} outputRatio={9 / 16} selectedClipId={null} playhead={null} onSelect={vi.fn()} />);
    expect(screen.getByText("No cuts were made from this recording.")).toBeInTheDocument();
  });
});
