import { useEffect, useRef, useState, type PointerEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Smartphone } from "lucide-react";
import { toast } from "sonner";
import { send, type Row } from "@/api/client";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { obj } from "@/lib/data";

type Region = { x: number; y: number; w: number; h: number };
type Part = "upper" | "lower";
type Policy = {
  mode: "inherit" | "blur" | "split";
  upper: Region | null;
  lower: Region | null;
  karaoke: boolean;
  hook: boolean;
  cover: boolean;
};
const parts = [
  ["upper", "主播 · 上方 35%"],
  ["lower", "主画面 · 下方 65%"],
] as const;
const flags = [
  ["karaoke", "字幕版逐词高亮"],
  ["hook", "正片开头 3 秒标题条"],
  ["cover", "峰值帧大字封面"],
] as const;
const axes = [
  ["x", "左"],
  ["y", "上"],
  ["w", "宽"],
  ["h", "高"],
] as const;
const defaults: Policy = {
  mode: "inherit",
  upper: null,
  lower: null,
  karaoke: false,
  hook: false,
  cover: false,
};
const full = { x: 0, y: 0, w: 10000, h: 10000 };
function point(event: PointerEvent<HTMLDivElement>) {
  const r = event.currentTarget.getBoundingClientRect();
  const clamp = (n: number) =>
    Math.min(10000, Math.max(0, Math.round(n * 10000)));
  return {
    x: clamp((event.clientX - r.left) / r.width),
    y: clamp((event.clientY - r.top) / r.height),
  };
}

function RegionEditor({
  value,
  change,
}: {
  value: Policy;
  change: (part: Part, region: Region | null) => void;
}) {
  const [part, setPart] = useState<Part>("upper");
  const [file, setFile] = useState<File | null>(null);
  const player = useRef<HTMLVideoElement>(null);
  const [duration, setDuration] = useState(0);
  const [previewError, setPreviewError] = useState(false);
  const drag = useRef<{ id: number; x: number; y: number } | null>(null);
  useEffect(() => {
    const video = player.current;
    if (!file || !video) return;
    // 只接受当前页面为所选视频创建的本地对象地址，不使用文件名或输入框文本。
    const source = URL.createObjectURL(file);
    const prefix = `blob:${window.location.origin}/`;
    if (
      !source.startsWith(prefix) ||
      !/^[a-zA-Z0-9-]+$/.test(source.slice(prefix.length))
    ) {
      URL.revokeObjectURL(source);
      setFile(null);
      setPreviewError(true);
      return;
    }
    video.src = source;
    return () => {
      video.removeAttribute("src");
      URL.revokeObjectURL(source);
    };
  }, [file]);
  const current = value[part];
  function move(event: PointerEvent<HTMLDivElement>) {
    const start = drag.current;
    if (!start || start.id !== event.pointerId) return;
    const end = point(event);
    const w = Math.abs(start.x - end.x),
      h = Math.abs(start.y - end.y);
    if (w && h)
      change(part, {
        x: Math.min(end.x, start.x),
        y: Math.min(end.y, start.y),
        w,
        h,
      });
  }
  return (
    <div className="space-y-3">
      <label className="block text-sm">
        选择本地视频预览（仅在浏览器打开）
        <input
          className="block max-w-full text-xs"
          type="file"
          accept="video/*"
          onChange={(event) => {
            const selected = event.currentTarget.files?.[0] ?? null;
            event.currentTarget.value = "";
            drag.current = null;
            setDuration(0);
            const invalid = Boolean(
              selected?.type && !selected.type.startsWith("video/"),
            );
            setPreviewError(invalid);
            setFile(invalid ? null : selected);
          }}
        />
      </label>
      <div className="flex flex-wrap gap-2">
        {parts.map(([key, label]) => (
          <Button
            key={key}
            type="button"
            size="sm"
            variant={part === key ? "default" : "outline"}
            aria-pressed={part === key}
            onClick={() => setPart(key)}
          >
            {label}
            {value[key] ? " ✓" : ""}
          </Button>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">
        分别拖动框选两个区域，或填写占原图的百分比。画面会等比放大并居中裁满各区。
      </p>
      {file && !previewError ? (
        <div className="relative mx-auto w-fit max-w-full">
          <video
            ref={player}
            className="block max-h-[35vh] max-w-full"
            muted
            playsInline
            onLoadedMetadata={(e) => {
              const seconds = e.currentTarget.duration;
              if (Number.isFinite(seconds)) setDuration(seconds);
            }}
            onError={() => {
              setFile(null);
              setPreviewError(true);
            }}
          />
          <div
            data-testid="portrait-frame"
            className="absolute inset-0 cursor-crosshair touch-none select-none"
            onPointerDown={(e) => {
              if (e.button !== 0 || drag.current) return;
              e.currentTarget.setPointerCapture(e.pointerId);
              drag.current = { id: e.pointerId, ...point(e) };
            }}
            onPointerMove={move}
            onPointerUp={(e) => {
              move(e);
              drag.current = null;
            }}
            onLostPointerCapture={() => {
              drag.current = null;
            }}
          >
            {parts.map(([key, label]) => {
              const r = value[key];
              return (
                r && (
                  <span
                    key={key}
                    className={
                      "pointer-events-none absolute overflow-hidden border-2 text-xs text-white " +
                      (key === "upper"
                        ? "border-sky-400 bg-sky-500/20"
                        : "border-amber-400 bg-amber-500/20")
                    }
                    style={{
                      left: r.x / 100 + "%",
                      top: r.y / 100 + "%",
                      width: r.w / 100 + "%",
                      height: r.h / 100 + "%",
                    }}
                  >
                    <span className="bg-black/70">{label}</span>
                  </span>
                )
              );
            })}
          </div>
        </div>
      ) : previewError ? (
        <p role="alert">浏览器无法播放该视频，请更换预览文件或直接填写选区。</p>
      ) : null}
      {file && !previewError && duration > 0 && (
        <label className="flex items-center gap-2 text-xs">
          预览位置
          <input
            type="range"
            min="0"
            max={duration}
            step="0.05"
            defaultValue={0}
            className="flex-1"
            onChange={(e) => {
              if (player.current)
                player.current.currentTime = e.currentTarget.valueAsNumber;
            }}
          />
        </label>
      )}
      <div className="grid grid-cols-4 gap-2">
        {axes.map(([axis, label]) => (
          <label key={axis} className="text-xs">
            {label}（%）
            <input
              type="number"
              min={axis === "h" || axis === "w" ? 0.01 : 0}
              step="0.01"
              max={100}
              value={current ? current[axis] / 100 : ""}
              placeholder={String(full[axis] / 100)}
              className="mt-1 w-full rounded border bg-background p-1"
              onChange={(e) => {
                const next = e.currentTarget.valueAsNumber;
                change(
                  part,
                  Number.isFinite(next)
                    ? { ...(current ?? full), [axis]: Math.round(next * 100) }
                    : null,
                );
              }}
            />
          </label>
        ))}
      </div>
      <Button
        type="button"
        size="sm"
        variant="ghost"
        onClick={() => change(part, null)}
      >
        清除当前选区
      </Button>
    </div>
  );
}

export function RoomPortrait({ room }: { room: Row }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [value, setValue] = useState<Policy>(defaults);
  const query = useQueryClient();
  const invalid =
    value.mode === "split" &&
    parts.some(([key]) => {
      const r = value[key];
      return (
        !r ||
        r.x < 0 ||
        r.y < 0 ||
        r.w <= 0 ||
        r.h <= 0 ||
        r.x + r.w > 10000 ||
        r.y + r.h > 10000
      );
    });
  async function save() {
    setBusy(true);
    setError("");
    try {
      await send(`/api/rooms/${room.id}`, "PATCH", {
        room_config: { portrait: value },
      });
      setOpen(false);
      await query.invalidateQueries({ queryKey: ["api"] });
      toast.success("本房间竖屏设置已保存");
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : "保存失败，选区已保留",
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (busy) return;
        if (next) {
          setValue({ ...defaults, ...obj(obj(room.room_config).portrait) });
          setError("");
        }
        setOpen(next);
      }}
    >
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost">
          <Smartphone className="size-3" />
          竖屏制作
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>竖屏制作</DialogTitle>
          <DialogDescription>
            仅影响本房间之后的渲染。选择模板后输出 1080 × 1920。
          </DialogDescription>
        </DialogHeader>
        <fieldset className="space-y-4" disabled={busy}>
          <label className="flex items-center justify-between gap-2 text-sm">
            画面布局
            <select
              className="rounded border bg-background p-2"
              value={value.mode}
              onChange={(e) =>
                setValue({ ...value, mode: e.target.value as Policy["mode"] })
              }
            >
              <option value="inherit">沿用全局设置</option>
              <option value="blur">动态模糊背景</option>
              <option value="split">双区同框</option>
            </select>
          </label>
          {value.mode === "split" && (
            <RegionEditor
              value={value}
              change={(part, r) => setValue((old) => ({ ...old, [part]: r }))}
            />
          )}
          {invalid && (
            <p className="text-xs text-muted-foreground">
              请设置两个完整且不越界的区域。
            </p>
          )}
          {value.mode !== "inherit" && (
            <div className="grid gap-2">
              {flags.map(([key, label]) => (
                <label className="flex items-center gap-2 text-sm" key={key}>
                  <input
                    type="checkbox"
                    checked={value[key]}
                    onChange={(e) =>
                      setValue({ ...value, [key]: e.target.checked })
                    }
                  />
                  {label}
                </label>
              ))}
              <p className="text-xs text-muted-foreground">
                逐词高亮需要启用烧录字幕并有词级时间。没有可用标题时保留原画面。
              </p>
            </div>
          )}
          {error && <p role="alert">{error}</p>}
          <Button type="button" onClick={save} disabled={invalid}>
            {busy ? "保存中…" : "保存竖屏设置"}
          </Button>
        </fieldset>
      </DialogContent>
    </Dialog>
  );
}
