import type { Clip, Job } from "./types";

/** What an unfinished cut is doing, in the words the strip and the clip board share. */
export const clipStateWords: Record<Clip["state"], string | null> = { queued: "Waiting", rendering: "Rendering", failed: "Failed", complete: null };

/** A cut's first words. Fast cuts have no transcript, so the engine names them "Cut 01", which their number already says. */
export const openingWords = (clip: Pick<Clip, "openingLine">): string => /^cut \d+$/i.test(clip.openingLine.trim()) ? "" : clip.openingLine.trim();

/** One cut's place on its recording, in percent from its start. */
export type StripCut = { clip: Clip; at: number; size: number };

/** Seconds the strip stands for. Until the recording's length is known it ends with the last cut. */
export function stripSeconds(job: Pick<Job, "clips" | "sourceDurationSeconds">): number {
  return job.clips.reduce((longest, clip) => Math.max(longest, clip.end), job.sourceDurationSeconds || 0);
}

/** Places every cut to scale, in the order the recording plays. */
export function placeCuts(clips: Clip[], seconds: number): StripCut[] {
  if (!seconds) return [];
  return [...clips]
    .sort((first, second) => first.start - second.start || first.index - second.index)
    .map((clip) => ({ clip, at: clip.start / seconds * 100, size: (clip.end - clip.start) / seconds * 100 }));
}

/** Between two pictures on the line. */
const PICTURE_GAP = 2;

/**
 * Stands the pictures side by side above the line. Each is as wide as its cut
 * lasted, but never narrower than one still, or than an equal share of the line
 * when there is no room for that. Pictures that would collide move apart evenly
 * around the places they came from, so none covers another however close, or
 * shared, their footage is. `cuts` must be in playing order; `line` and `still`
 * are widths in pixels.
 */
export function placePictures(cuts: StripCut[], line: number, still: number): { left: number; width: number }[] {
  const room = line - PICTURE_GAP * (cuts.length - 1);
  const least = Math.min(still, room / cuts.length);
  const wanted = cuts.map(({ size }) => Math.max(least, size / 100 * line - PICTURE_GAP));
  // Too much to fit: the long ones give way, each by the same share of what it has to spare.
  const spare = wanted.reduce((sum, width) => sum + width - least, 0);
  const over = wanted.reduce((sum, width) => sum + width, 0) - room;
  const widths = wanted.map((width) => over > 0 && spare > 0 ? width - (width - least) * over / spare : width);
  // Measured from a packed row, pictures only collide where the values fall, so
  // averaging each falling run is the smallest total move (isotonic regression).
  const packed = widths.map((_, index) => widths.slice(0, index).reduce((sum, width) => sum + width + PICTURE_GAP, 0));
  const runs: { sum: number; count: number }[] = [];
  cuts.forEach(({ at }, index) => {
    let run = { sum: at / 100 * line - packed[index], count: 1 };
    for (let previous = runs.at(-1); previous && previous.sum / previous.count > run.sum / run.count; previous = runs.at(-1)) {
      run = { sum: previous.sum + run.sum, count: previous.count + run.count };
      runs.pop();
    }
    runs.push(run);
  });
  const last = room - widths.reduce((sum, width) => sum + width, 0);
  return runs
    .flatMap((run) => Array<number>(run.count).fill(Math.max(0, Math.min(last, run.sum / run.count))))
    .map((offset, index) => ({ left: offset + packed[index], width: widths[index] }));
}

/** The cut playing at this moment of the recording, or the nearest one. */
export function cutAt(cuts: StripCut[], percent: number): StripCut | undefined {
  const away = ({ at, size }: StripCut) => Math.max(at - percent, percent - at - size, 0);
  return cuts.reduce<StripCut | undefined>((nearest, cut) => !nearest || away(cut) < away(nearest) ? cut : nearest, undefined);
}
