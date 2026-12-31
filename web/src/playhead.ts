import { useSyncExternalStore } from "react";

/**
 * Where the preview is playing, in seconds. It moves several times a second, so
 * only the readouts that show it listen. Kept as ordinary state it redrew the
 * whole Workspace on every tick, every clip tile included.
 */
export type Playhead = { move: (seconds: number) => void; read: () => number; listen: (moved: () => void) => () => void };

export function createPlayhead(): Playhead {
  let position = 0;
  const listeners = new Set<() => void>();
  return {
    move(seconds) {
      if (seconds === position) return;
      position = seconds;
      listeners.forEach((moved) => moved());
    },
    read: () => position,
    listen(moved) {
      listeners.add(moved);
      return () => listeners.delete(moved);
    },
  };
}

export const usePlayhead = (playhead: Playhead): number => useSyncExternalStore(playhead.listen, playhead.read);
