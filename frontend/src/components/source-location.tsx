import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { obj, rows, text, time } from "@/lib/data";

const states: Record<string, string> = {
  located: "已定位",
  gap: "缺少原片",
  ambiguous: "原片时间重叠，归属待确认",
  partial: "部分区间可定位",
  unknown: "时间或分段未知",
};

const bases: Record<string, string> = {
  platform_event: "平台事件时间",
  estimated_from_receipt: "按接收时间估算",
  import_media_offset: "导入的媒体时间",
  event_window: "事件范围",
  candidate_window: "候选范围",
  segment_local: "分段内时间",
};

export const precisionLabels: Record<string, string> = {
  word: "字词定位",
  sentence: "句级定位",
  segment: "段级定位",
  unknown: "定位精度未知",
};

function seconds(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function range(start: unknown, end: unknown): string {
  if (!seconds(start) || !seconds(end) || end < start) return "未知";
  const format = (v: number) => String(Number(v.toFixed(3)));
  return start === end
    ? `${format(start)} 秒`
    : `${format(start)}–${format(end)} 秒`;
}

function SourceVideo({ url, start }: { url: string; start: number }) {
  const [error, setError] = useState("");
  return (
    <div>
      <video
        aria-label="定位到原片"
        controls
        preload="metadata"
        className="aspect-video w-full rounded-lg bg-black"
        src={url}
        onLoadedMetadata={(event) => {
          const video = event.currentTarget;
          if (!Number.isFinite(video.duration) || start > video.duration) {
            setError("文件时长与定位记录不符，请核对原片。");
            return;
          }
          video.currentTime = start;
        }}
        onError={() => setError("原片无法播放，请检查文件和访问权限。")}
      />
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

function SourceRanges({
  value,
  restricted,
}: {
  value: unknown;
  restricted: boolean;
}) {
  const location = obj(value);
  const [index, select] = useState(0);
  const usable = location.status === "located" || location.status === "partial";
  const spans = rows(location.spans);
  const span = spans[index];
  const playable = (item: (typeof spans)[number]) =>
    usable &&
    !restricted &&
    item.status === "located" &&
    Number.isSafeInteger(location.session_id) &&
    Number.isSafeInteger(item.segment_id) &&
    seconds(item.source_start_s) &&
    seconds(item.source_end_s) &&
    item.source_end_s >= item.source_start_s &&
    item.media_url ===
      `/api/sessions/${location.session_id}/segments/${item.segment_id}/source`;
  return (
    <>
      <div className="space-y-1 text-xs text-muted-foreground">
        <p>
          场次 #{text(location.session_id)} ·{" "}
          {bases[text(location.time_basis)] || "时间依据未知"} ·{" "}
          {range(location.session_start_s, location.session_end_s)}
        </p>
        {(location.time_basis === "platform_event" ||
          location.time_basis === "estimated_from_receipt" ||
          location.occurred_at != null ||
          location.collected_at != null) && (
          <p>
            事件发生 {time(location.occurred_at)} · 采集{" "}
            {time(location.collected_at)}
          </p>
        )}
        {location.evidence_id != null && (
          <p className="break-all">证据 {text(location.evidence_id)}</p>
        )}
      </div>
      <ul className="space-y-2">
        {spans.map((item, i) => (
          <li
            key={`${item.segment_id}:${item.session_start_s}:${i}`}
            className="flex flex-wrap items-center justify-between gap-2 rounded border p-2 text-sm"
          >
            <span>
              {item.status === "located"
                ? text(item.file_name, "原片")
                : states[text(item.status)] || states.unknown}
              {item.reconnect === true ? " · 重连后的首段" : ""}
              <small className="block text-muted-foreground">
                场次 {range(item.session_start_s, item.session_end_s)}
                {item.status === "located" &&
                  ` · 文件内 ${range(item.source_start_s, item.source_end_s)}`}
              </small>
            </span>
            {playable(item) && (
              <Button
                size="sm"
                variant="outline"
                aria-pressed={i === index}
                onClick={() => select(i)}
              >
                定位到分段 #{text(item.segment_id)}
              </Button>
            )}
          </li>
        ))}
      </ul>
      {restricted && (
        <p className="text-sm">当前审核权限可播放审片页上的候选预览。</p>
      )}
      {!restricted && usable && !spans.some(playable) && (
        <p className="text-sm">该记录缺少可播放的原片位置。</p>
      )}
      {span && playable(span) && (
        <SourceVideo
          key={`${span.media_url}:${span.source_start_s}`}
          url={String(span.media_url)}
          start={Number(span.source_start_s)}
        />
      )}
    </>
  );
}

export function SourceLocationButton({
  value,
  restricted = false,
}: {
  value: unknown;
  restricted?: boolean;
}) {
  const location = obj(value);
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          原片定位
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>原片定位</DialogTitle>
          <DialogDescription>
            {states[text(location.status)] || states.unknown}
          </DialogDescription>
        </DialogHeader>
        <SourceRanges value={value} restricted={restricted} />
      </DialogContent>
    </Dialog>
  );
}
