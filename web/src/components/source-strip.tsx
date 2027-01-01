import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { clipStateWords, cutAt, openingWords, placeCuts, placePictures, stripSeconds } from "../source-strip";
import { usePlayhead, type Playhead } from "../playhead";
import { formatSeconds } from "../status-format";
import type { Clip, Job } from "../types";
import { isTerminalJob } from "./processing-state";

/** The height of the film in pixels. Its stills keep the output's own shape. */
const FILM = 96;
/** More cuts than this are too thin for pictures, so they only light the line. */
const FILMED_CUTS = 11;

function PlayheadMark({ playhead, start, seconds }: { playhead: Playhead; start: number; seconds: number }) {
  return <i className="source-strip-playhead" style={{ left: `${Math.min(100, (start + usePlayhead(playhead)) / seconds * 100)}%` }} />;
}

/** One still repeated for as long as the cut lasts, the way an editing timeline shows footage. */
function Film({ url, ratio, width }: { url: string; ratio: number; width: number }) {
  const [missing, setMissing] = useState(false);
  if (missing) return null;
  // Whole stills only: they widen or narrow a little rather than end in a sliver.
  const stills = Math.max(1, Math.round(width / (FILM * ratio)));
  return <svg>
    {Array.from({ length: stills }, (_, index) => <svg key={index} x={index * width / stills} width={width / stills - (index < stills - 1 ? 1 : 0)} height={FILM} viewBox={`0 0 ${ratio} 1`} preserveAspectRatio="xMidYMid slice">
      {/* Stills carry black bars beside the picture; covering the output's own shape leaves them out. */}
      <image href={url} width={ratio} height={1} preserveAspectRatio="xMidYMid slice" onError={() => setMissing(true)} />
    </svg>)}
  </svg>;
}

/**
 * The whole recording as one line, to scale, with every cut standing on it as
 * the footage it took. The list below holds the controls; the line repeats them
 * for the pointer and shows progress: hollow while planned, moving while
 * rendering, filled with the cut's own footage once finished.
 */
export function SourceStrip({ job, outputRatio, selectedClipId, playhead, onSelect }: { job: Job; outputRatio: number; selectedClipId: string | null; playhead: Playhead | null; onSelect: (clip: Clip) => void }) {
  const seconds = stripSeconds(job);
  const cuts = placeCuts(job.clips, seconds);
  const listed = cuts.length > FILMED_CUTS;
  const selected = cuts.find(({ clip }) => clip.id === selectedClipId)?.clip;
  const line = useRef<HTMLDivElement>(null);
  const [lineWidth, setLineWidth] = useState(300);
  useLayoutEffect(() => {
    const element = line.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const measure = () => { if (element.clientWidth) setLineWidth(element.clientWidth); };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const pictures = listed ? [] : placePictures(cuts, lineWidth, FILM * outputRatio);
  const list = useRef<HTMLDivElement>(null);
  const selectedRow = selected ? cuts.findIndex(({ clip }) => clip === selected) : -1;
  // Choosing a cut elsewhere brings its row into view, moving only the list.
  useEffect(() => {
    const box = list.current;
    const row = box?.querySelectorAll<HTMLElement>("li")[selectedRow];
    if (!box || !row) return;
    const top = row.offsetTop - box.offsetTop;
    box.scrollTop = Math.min(top, Math.max(box.scrollTop, top + row.offsetHeight - box.clientHeight));
  }, [listed, selectedRow]);
  const heard = !cuts.length && !isTerminalJob(job) && seconds ? Math.min(100, (job.transcriptionProcessedSeconds || 0) / seconds * 100) : 0;
  return <div className={`source-strip ${listed ? "listed" : ""}`} style={{ "--film-height": `${FILM}px`, "--strip-digits": String(job.clips.length).length } as CSSProperties}>
    <div
      ref={line}
      className={`source-strip-line ${cuts.length ? "" : "bare"}`}
      aria-hidden="true"
      // Hundreds of marks are thinner than a pointer, so the line itself answers with the cut at that moment.
      onClick={listed ? (event) => {
        const box = event.currentTarget.getBoundingClientRect();
        const cut = cutAt(cuts, (event.clientX - box.left) / box.width * 100);
        if (cut) onSelect(cut.clip);
      } : undefined}
    >
      {heard > 0 && <i className="source-strip-heard" style={{ width: `${heard}%` }} />}
      {cuts.map(({ clip, at, size }, index) => {
        const state = `${clip.state} ${clip.id === selectedClipId ? "active" : ""}`;
        const picture = pictures[index];
        if (!picture) return <i key={clip.id} className={`source-strip-cut ${state}`} style={{ left: `${at}%`, width: `calc(${size}% - 1px)` }} />;
        return <div key={clip.id} className={`source-strip-cut ${state}`} title={`${clip.index}. ${openingWords(clip) || `${formatSeconds(clip.start)} to ${formatSeconds(clip.end)}`}`} style={{ left: picture.left, width: picture.width }} onClick={() => onSelect(clip)}>
          {clip.state === "complete" && clip.thumbnailUrl && <Film key={clip.thumbnailUrl} url={clip.thumbnailUrl} ratio={outputRatio} width={picture.width} />}
        </div>;
      })}
      {!listed && cuts.map(({ clip, at, size }) => <i key={clip.id} className={`source-strip-span ${clip.id === selectedClipId ? "active" : ""}`} style={{ left: `${at}%`, width: `${size}%` }} />)}
      {playhead && selected && <PlayheadMark playhead={playhead} start={selected.start} seconds={seconds} />}
    </div>
    <div className="source-strip-ends"><span>0:00</span>{seconds > 0 && <span>{formatSeconds(seconds)}</span>}</div>
    {cuts.length > 0 ? <div ref={list} className="source-strip-scroll">
      <ol className="source-strip-list">
        {cuts.map(({ clip }) => <li key={clip.id}>
          <button type="button" aria-pressed={clip.id === selectedClipId} onClick={() => onSelect(clip)}>
            <strong>{clip.index}</strong>
            {openingWords(clip) && <span className="source-strip-words" title={clip.openingLine}>{openingWords(clip)}</span>}
            <span className="source-strip-range">{formatSeconds(clip.start)} to {formatSeconds(clip.end)}{clipStateWords[clip.state] && <em>{clipStateWords[clip.state]}</em>}</span>
          </button>
        </li>)}
      </ol>
    </div> : <p className="source-strip-note">{heard ? `Heard ${formatSeconds(job.transcriptionProcessedSeconds || 0)} of ${formatSeconds(seconds)}` : isTerminalJob(job) ? "No cuts were made from this recording." : "Cuts appear here as soon as they are chosen."}</p>}
  </div>;
}
