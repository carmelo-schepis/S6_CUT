import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { Progress } from "./common";

describe("Progress accessibility", () => {
  it("exposes determinate progress with its value and label", () => {
    render(<Progress value={42.6} label="Rendering" />);
    expect(screen.getByRole("progressbar", { name: "Rendering: 43%" }).getAttribute("aria-valuenow")).toBe("43");
    expect(screen.getByRole("progressbar").getAttribute("aria-valuemin")).toBe("0");
    expect(screen.getByRole("progressbar").getAttribute("aria-valuemax")).toBe("100");
    expect(screen.getByRole("progressbar").getAttribute("aria-valuetext")).toBe("43%");
  });

  it("exposes indeterminate progress without a fabricated value", () => {
    render(<Progress value={0} label="Transcribing" indeterminate />);
    const progressbar = screen.getByRole("progressbar", { name: "Transcribing: percentage unavailable" });
    expect(progressbar.hasAttribute("aria-valuenow")).toBe(false);
    expect(progressbar.hasAttribute("aria-valuetext")).toBe(false);
  });
});
