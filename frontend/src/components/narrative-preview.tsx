import { useEffect, useRef, useState } from "react";
import type { Schemas } from "@/api/client";
import { Button } from "@/components/ui/button";

export function NarrativePreview({ view }: { view: Schemas["NarrativeView"] }) {
  const video = useRef<HTMLVideoElement>(null);
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [position, setPosition] = useState(0);
  const [error, setError] = useState("");
  const seekFrame = useRef<number | undefined>(undefined);
  const pieces = view.pieces;
  const piece = pieces?.[index];
  const fps = view.fps || 30;
  const url =
    piece &&
    piece.media_url ===
      `/api/sessions/${piece.session_id}/segments/${piece.segment_id}/source`
      ? piece.media_url
      : null;
  useEffect(() => {
    const pauseHidden = () => {
      if (document.hidden) {
        video.current?.pause();
        setPlaying(false);
      }
    };
    document.addEventListener("visibilitychange", pauseHidden);
    return () => document.removeEventListener("visibilitychange", pauseHidden);
  }, []);
  useEffect(() => {
    const element = video.current;
    if (!element || !piece || !playing || !url) return;
    let active = true,
      timer = 0;
    const advance = () => {
      if (!active) return;
      const frame =
        Math.floor(element.currentTime * fps) -
        piece.source_in +
        piece.sequence_in;
      if (frame >= piece.sequence_out || element.ended) {
        element.pause();
        if (pieces && index + 1 < pieces.length) {
          if (!pieces[index + 1].media_url) setPlaying(false);
          seekFrame.current = undefined;
          setIndex(index + 1);
          setPosition(pieces[index + 1].sequence_in);
        } else {
          setPlaying(false);
          setPosition(piece.sequence_out);
        }
      } else {
        setPosition(Math.max(piece.sequence_in, frame));
        timer = requestAnimationFrame(advance);
      }
    };
    const start = () => {
      const end =
        (piece.source_in + piece.sequence_out - piece.sequence_in) / fps;
      if (
        Number.isFinite(element.duration) &&
        element.duration + 1 / fps < end
      ) {
        setError("原片时长短于登记的出点。");
        setPlaying(false);
        return;
      }
      if (
        element.currentTime < piece.source_in / fps ||
        element.currentTime >= end
      )
        element.currentTime = piece.source_in / fps;
      void element
        .play()
        .then(() => {
          if (active) timer = requestAnimationFrame(advance);
        })
        .catch((e: Error) => {
          if (active) {
            setError(e.message);
            setPlaying(false);
          }
        });
    };
    if (element.readyState >= 1) start();
    else element.addEventListener("loadedmetadata", start, { once: true });
    return () => {
      active = false;
      cancelAnimationFrame(timer);
      element.removeEventListener("loadedmetadata", start);
      element.pause();
    };
  }, [playing, index, piece, pieces, fps, url]);
  if (!piece || !pieces) return null;
  function seekTo(frame: number) {
    const next =
      pieces?.findIndex(
        (p) => p.sequence_in <= frame && frame < p.sequence_out,
      ) ?? -1;
    if (!pieces || next < 0) return;
    const selected = pieces[next];
    const target = selected.source_in + frame - selected.sequence_in;
    setPlaying(false);
    setPosition(frame);
    setError("");
    seekFrame.current = target;
    if (next === index && video.current && video.current.readyState >= 1) {
      video.current.currentTime = target / fps;
    }
    setIndex(next);
  }
  const subtitles = (view.cues || []).filter(
    (c) => c.kind === "subtitle" && c.start <= position && position < c.end,
  );
  return (
    <section className="space-y-2">
      {url ? (
        <video
          key={index}
          ref={video}
          src={url}
          aria-label="多段草稿预览"
          className="aspect-video w-full max-w-2xl rounded-md bg-black"
          preload="metadata"
          onLoadedMetadata={(e) => {
            e.currentTarget.currentTime =
              (seekFrame.current ?? piece.source_in) / fps;
          }}
          onError={() => {
            setError("无法读取这段原片。");
            setPlaying(false);
          }}
        />
      ) : (
        <p role="alert">第 {piece.item + 1} 段缺少可播放的原片。</p>
      )}
      {subtitles.length > 0 && <p>{subtitles.map((s) => s.text).join(" ")}</p>}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          disabled={!url}
          onClick={() => {
            if (!playing && position === view.frames) {
              seekFrame.current = undefined;
              setIndex(0);
              setPosition(0);
            }
            setPlaying(!playing);
            setError("");
          }}
        >
          {playing ? "暂停预览" : "播放草稿"}
        </Button>
        <label>
          跳至片段{" "}
          <select
            value={index}
            onChange={(e) => {
              const i = Number(e.target.value);
              seekTo(pieces[i].sequence_in);
            }}
          >
            {pieces.map((p, i) => (
              <option key={i} value={i}>
                {p.item + 1} · {view.draft.ranges[p.item]?.label} · 场次{" "}
                {p.session_id}
              </option>
            ))}
          </select>
        </label>
        <span>
          {(position / fps).toFixed(2)} /{" "}
          {((view.frames || 0) / fps).toFixed(2)} 秒
        </span>
      </div>
      {error && <p role="alert">{error}</p>}
      <details>
        <summary>剪辑点与弹幕标记</summary>
        <ul>
          {view.cues
            ?.filter((c) => c.kind !== "subtitle")
            .map((c, i) => (
              <li key={i}>
                <button type="button" onClick={() => seekTo(c.start)}>
                  第 {c.start} 帧 · {c.kind === "cut" ? "剪辑点" : "弹幕"} ·{" "}
                  {c.text}
                </button>
              </li>
            ))}
        </ul>
      </details>
    </section>
  );
}
