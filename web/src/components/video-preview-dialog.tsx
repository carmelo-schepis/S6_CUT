import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { LibraryAsset } from "../types";
import { Message } from "./common";

export type PreviewableAsset = Pick<LibraryAsset, "id" | "title" | "mediaType" | "previewUrl">;

export function VideoPreviewDialog({ asset, opener, onClose, onMediaError, children }: { asset: PreviewableAsset; opener: HTMLButtonElement | null; onClose: () => void; onMediaError?: () => void; children?: ReactNode }) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const [playing, setPlaying] = useState(false);
  const [hasPlayed, setHasPlayed] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // The teardown below pauses and rewinds the preview, so it must run only when
  // the dialog really closes. Callers hand fresh callback identities down on
  // every parent render, and the Library re-renders whenever it revalidates —
  // on window focus, on a cross-tab signal, or when a background render
  // publishes a clip — which would otherwise reset playback mid-watch.
  const onCloseRef = useRef(onClose);
  const heading = `${asset.title} ${asset.mediaType.startsWith("video/") ? "video preview" : "details"}`;
  const headingRef = useRef<HTMLHeadingElement>(null);
  const [headingScrolls, setHeadingScrolls] = useState(false);
  const openerRef = useRef(opener);
  useEffect(() => { onCloseRef.current = onClose; openerRef.current = opener; });

  // A title longer than its three lines is a Tab stop, so the keyboard can scroll it.
  // Otherwise it stays focusable (-1): a window made wider must not drop its focus onto the page.
  useEffect(() => {
    const element = headingRef.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => setHeadingScrolls(element.scrollHeight > element.clientHeight + 1));
    observer.observe(element);
    return () => observer.disconnect();
  }, [heading]);

  // The button that started the video is gone once it plays, so the video takes its focus.
  useEffect(() => {
    if (playing && document.activeElement === document.body) videoRef.current?.focus({ preventScroll: true });
  }, [playing]);

  useLayoutEffect(() => {
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const dialog = event.currentTarget as HTMLElement;
      const focusable = [...dialog.querySelectorAll<HTMLElement>("button, [href], input, select, textarea, video[controls], [tabindex]:not([tabindex=\"-1\"])")]
        .filter((element) => !element.hasAttribute("disabled"));
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable.at(-1) || first;
      // The title is not a stop while it fits, but can still hold focus.
      const outside = !focusable.includes(document.activeElement as HTMLElement);
      if (event.shiftKey && (outside || document.activeElement === first)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    const dialog = document.getElementById(`video-preview-${asset.id}`);
    dialog?.addEventListener("keydown", onKeyDown);
    const video = videoRef.current;
    return () => {
      dialog?.removeEventListener("keydown", onKeyDown);
      video?.pause();
      if (video) {
        try { video.currentTime = 0; } catch { /* Some media implementations reject seeking before metadata loads. */ }
      }
      document.body.style.overflow = previousOverflow;
      const returnTo = openerRef.current;
      if (returnTo?.isConnected) returnTo.focus();
    };
  }, [asset.id]);

  const play = async () => {
    const video = videoRef.current;
    if (!video) return;
    setError(null);
    try {
      await video.play();
    } catch {
      setError("This video preview could not be played.");
    }
  };

  return <div className="video-preview-backdrop" onClick={onClose}>
    <section
      id={`video-preview-${asset.id}`}
      className={`video-preview-dialog${children ? " asset-preview-dialog" : ""}`}
      role="dialog"
      aria-modal="true"
      aria-labelledby={`video-preview-title-${asset.id}`}
      tabIndex={-1}
      onClick={(event) => event.stopPropagation()}
    >
      <div className="video-preview-header">
        <h2 id={`video-preview-title-${asset.id}`} ref={headingRef} tabIndex={headingScrolls ? 0 : -1} title={heading}>{heading}</h2>
        <button ref={closeRef} className="icon-button video-preview-close" type="button" aria-label="Close video preview" onClick={onClose}>×</button>
      </div>
      <div className="asset-preview-body">
      {asset.mediaType.startsWith("video/") && asset.previewUrl && <div className="video-preview-stage">
        <video
          ref={videoRef}
          className="video-preview-video"
          src={asset.previewUrl}
          controls
          playsInline
          preload="metadata"
          onPlay={() => { setPlaying(true); setHasPlayed(true); }}
          onPause={() => setPlaying(false)}
          onLoadedMetadata={() => setError(null)}
          onEnded={() => { setPlaying(false); setHasPlayed(true); }}
          onError={() => { setPlaying(false); setError("This video preview could not be loaded."); onMediaError?.(); }}
        />
        {!playing && <button className="video-preview-play" type="button" aria-label={hasPlayed ? "Replay video" : "Play video"} onClick={() => void play()}>{hasPlayed ? "Replay video" : "Play video"}</button>}
        {error && <Message className="video-preview-error">{error}</Message>}
      </div>}
      {children}
      </div>
    </section>
  </div>;
}
