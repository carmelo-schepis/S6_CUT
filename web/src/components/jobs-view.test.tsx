import { describe, expect, it } from "vitest";
import type { Job } from "../types";
import { groupByDay } from "./jobs-view";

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
      [new Date(2026, 9, 12).toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric", year: "numeric" }), ["d"]],
    ]);
  });

  it("keeps same-calendar-date jobs from different years in separate groups", () => {
    const now = new Date(2026, 9, 17, 12, 0, 0);
    const groups = groupByDay([
      job("current-year", new Date(2025, 9, 12, 8).toISOString()),
      job("older-year", new Date(2024, 9, 12, 8).toISOString()),
    ], now);
    expect(groups).toHaveLength(2);
    expect(groups[0][1].map((item) => item.id)).toEqual(["current-year"]);
    expect(groups[1][1].map((item) => item.id)).toEqual(["older-year"]);
  });
});
