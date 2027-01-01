import { describe, expect, it } from "vitest";
import { cutAt, openingWords, placeCuts, placePictures, stripSeconds } from "./source-strip";
import type { Clip } from "./types";

const clip = (index: number, start: number, end: number) => ({ id: `clip-${index}`, index, start, end } as Clip);

describe("source strip", () => {
  it("stands for the whole recording, or up to the last cut until its length is known", () => {
    const clips = [clip(1, 10, 40), clip(2, 60, 95)];
    expect(stripSeconds({ clips, sourceDurationSeconds: 600 })).toBe(600);
    expect(stripSeconds({ clips, sourceDurationSeconds: null })).toBe(95);
    expect(stripSeconds({ clips: [], sourceDurationSeconds: undefined })).toBe(0);
  });

  it("places cuts to scale in the order the recording plays, not the order they rank", () => {
    const placed = placeCuts([clip(1, 300, 345), clip(2, 60, 90)], 600);
    expect(placed.map(({ clip: { index }, at, size }) => [index, at, size])).toEqual([[2, 10, 5], [1, 50, 7.5]]);
    expect(placeCuts([clip(1, 0, 10)], 0)).toEqual([]);
  });

  describe("pictures on the line", () => {
    const pictures = (times: [number, number][], seconds: number, line = 273, still = 54) => placePictures(placeCuts(times.map(([start, end], index) => clip(index + 1, start, end)), seconds), line, still);
    const apart = (placed: { left: number; width: number }[], line = 273) => {
      placed.forEach(({ left, width }, index) => {
        expect(left).toBeGreaterThanOrEqual(-0.01);
        expect(left + width).toBeLessThanOrEqual((placed[index + 1]?.left ?? line + 2) - 1.99);
      });
    };

    it("stand where their cuts are, as wide as they last, while there is room", () => {
      expect(pictures([[0, 100], [200, 300]], 400, 400).map(({ left, width }) => [left, width])).toEqual([[0, 98], [200, 98]]);
    });

    it("show a whole still for a short cut, at the very end too", () => {
      expect(pictures([[1755, 1795]], 1800)[0].width).toBe(54);
      expect(pictures([[1755, 1795]], 1800)[0].left).toBe(273 - 54);
    });

    it("stand side by side when cuts are close, share footage or are the same", () => {
      for (const times of [[[300, 330], [340, 370]], [[20, 65], [52, 97]], [[10, 40], [10, 40], [10, 40], [10, 40]]] as [number, number][][]) {
        const placed = pictures(times, 1800);
        apart(placed);
        placed.forEach(({ width }) => expect(width).toBeCloseTo(54));
      }
    });

    it("take room from the long cuts when the line is full, never from the short ones", () => {
      const placed = pictures([[0, 500], [500, 504], [504, 1000]], 1000);
      apart(placed);
      expect(placed[1].width).toBeCloseTo(54);
      const crowded = pictures(Array.from({ length: 11 }, (_, index) => [index, index + 1]), 3600);
      apart(crowded);
      crowded.forEach(({ width }) => expect(width).toBeGreaterThan(20));
    });

    it("fit the line at every width the column can have", () => {
      const back = (count: number) => Array.from({ length: count }, (_, index) => [index * 60, index * 60 + 60] as [number, number]);
      for (let line = 240; line <= 400; line += 1) for (let count = 1; count <= 11; count += 1) for (const seconds of [count * 60, 3600]) {
        const placed = pictures(back(count), seconds, line);
        expect(placed.every(({ left, width }) => Number.isFinite(left) && width > 15)).toBe(true);
        apart(placed, line);
      }
    });
  });

  it("answers a point on the line with the cut there, or the nearest one", () => {
    const cuts = placeCuts(Array.from({ length: 500 }, (_, index) => clip(index + 1, index * 10, index * 10 + 8)), 5000);
    expect(cutAt(cuts, 0.7)?.clip.index).toBe(4);
    expect(cutAt(cuts, 100)?.clip.index).toBe(500);
    expect(cutAt([], 50)).toBeUndefined();
  });

  it("drops the stand-in line of a cut that was never transcribed", () => {
    expect(openingWords({ openingLine: "Cut 07" })).toBe("");
    expect(openingWords({ openingLine: "  Cut 07 minutes off your commute " })).toBe("Cut 07 minutes off your commute");
  });
});
