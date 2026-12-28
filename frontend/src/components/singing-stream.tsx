import { useState } from "react";
import { useAuth } from "@/api/auth";
import { useApi, type Schemas } from "@/api/client";
import { useBackgroundJob } from "@/components/background-job";
import { ConfirmButton } from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { download } from "@/pages/library/shared";

export function SingingStream({ sid }: { sid: number }) {
  const [open, setOpen] = useState(false);
  const auth = useAuth();
  const path = "/api/sessions/" + sid + "/singing-stream";
  const job = useBackgroundJob(path, "歌回导出");
  const query = useApi<Schemas["SongExport"] | null>(
    path,
    false,
    open && auth.role === "admin",
  );
  const [message, setMessage] = useState("");
  if (auth.role !== "admin") return null;
  const result = query.data;
  function file(
    index: number,
    kind: "mp4" | "flac" | "playlist",
    label: string,
  ) {
    if (!result) return null;
    const url =
      path +
      "/" +
      encodeURIComponent(result.export_id) +
      "/" +
      index +
      "/" +
      kind;
    const name =
      kind === "playlist"
        ? "playlist.txt"
        : (index || "collection") + "." + kind;
    return (
      <a
        className="text-primary underline"
        href={url}
        download={name}
        onClick={(event) => {
          if (auth.mode !== "basic") return;
          event.preventDefault();
          void download(url, name).catch((error: Error) =>
            setMessage(error.message),
          );
        }}
      >
        {label}
      </a>
    );
  }
  return (
    <details
      className="rounded-xl border bg-card p-4"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary className="cursor-pointer font-medium">歌回切歌与歌单</summary>
      <div className="mt-3 space-y-3 text-sm">
        <p>
          录制结束并完成转写后使用。音乐候选可能包含背景音乐，请核对曲名和边界。
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <ConfirmButton
            title="导出本场歌回？"
            description="从原片生成单曲 MP4、FLAC、歌回总集和空降歌单。耗时与空间取决于录制时长，可在任务页取消。"
            disabled={job.busy}
            onConfirm={() => job.submit()}
          >
            导出歌回
          </ConfirmButton>
          {job.feedback}
          {job.progress != null && (
            <span>
              {job.progress}% {job.message}
            </span>
          )}
        </div>
        {query.isError && (
          <div role="alert">
            {query.error.message}{" "}
            <Button variant="outline" onClick={() => void query.refetch()}>
              重新读取歌单
            </Button>
          </div>
        )}
        {result && (
          <>
            <h3 className="font-medium">
              最近成功导出 · {result.tracks.length} 首
            </h3>
            {result.missing_transcripts > 0 && (
              <p role="status">
                已跳过 {result.missing_transcripts} 个缺少完整转写的分段。
              </p>
            )}
            <ol className="divide-y">
              {result.tracks.map((track, i) => (
                <li key={i} className="flex flex-wrap items-center gap-3 py-2">
                  <span>
                    {i + 1}. {track.title}
                  </span>
                  <span className="text-muted-foreground">
                    {track.source} · {track.evidence} · 原片{" "}
                    {track.start_s.toFixed(1)}–{track.end_s.toFixed(1)} 秒
                  </span>
                  {file(i + 1, "mp4", "MP4")} {file(i + 1, "flac", "FLAC")}
                </li>
              ))}
            </ol>
            <pre className="whitespace-pre-wrap rounded-md bg-muted p-3">
              {result.playlist}
            </pre>
            <div className="flex flex-wrap items-center gap-3">
              <Button
                variant="outline"
                size="sm"
                onClick={async () => {
                  try {
                    await navigator.clipboard.writeText(result.playlist);
                    setMessage("已复制空降歌单");
                  } catch {
                    setMessage("无法访问剪贴板，请手动复制上方歌单");
                  }
                }}
              >
                复制空降歌单
              </Button>
              {file(0, "mp4", "下载总集")} {file(0, "playlist", "下载歌单")}
            </div>
          </>
        )}
        {message && <p role="status">{message}</p>}
      </div>
    </details>
  );
}
