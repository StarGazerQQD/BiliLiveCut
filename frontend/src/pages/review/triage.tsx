import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Link } from "react-router";
import { useAction, type Row } from "@/api/client";
import { number, text } from "@/lib/data";
import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/workbench";
import { operationId } from "@/components/editorial-selection";

const advice: Record<string, string> = {
  recommend: "建议保留",
  reject: "建议驳回",
  needs_review: "人工复核",
  unknown: "暂无判断",
};
const confidence: Record<string, string> = {
  low: "低",
  mid: "中",
  high: "高",
  unknown: "未知",
};

export function TriageInfo({ item }: { item: Row }) {
  if (item.blinded || !item.advice) return null;
  return (
    <div className="mt-2 space-y-1 text-xs">
      <p>
        {advice[text(item.advice)]}
        {item.expand === true ? " · 缺少上下文，可检查相邻片段" : ""} ·
        语义置信度{confidence[text(item.bucket)]}
        {typeof item.confidence === "number"
          ? " " + item.confidence.toFixed(2)
          : ""}{" "}
        · {text(item.topic_title, "未分话题")}
      </p>
      {Array.isArray(item.suggestions) &&
        item.suggestions.map((note) => (
          <p className="text-muted-foreground" key={String(note)}>
            本房间建议 · {text(note)}（未改设置）
          </p>
        ))}
    </div>
  );
}

function releaseOnUnmount(audio: HTMLAudioElement | null) {
  if (audio)
    return () => {
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    };
}

export function PeakPlayer({ items }: { items: Row[] }) {
  const [active, setActive] = useState<number | null>(null);
  const current = items.findIndex((row) => row.id === active);
  function step(by: number) {
    const next = current < 0 ? (by > 0 ? 0 : items.length - 1) : current + by;
    if (items[next]) setActive(number(items[next].id));
  }
  useEffect(() => {
    function key(event: KeyboardEvent) {
      if (
        event.defaultPrevented ||
        event.ctrlKey ||
        event.altKey ||
        event.metaKey ||
        event.shiftKey ||
        event.repeat ||
        document.querySelector('[role="dialog"],[role="alertdialog"]') ||
        (event.target instanceof HTMLElement &&
          (event.target.isContentEditable ||
            event.target.closest("input,textarea,select,[role=combobox]")))
      )
        return;
      if (event.key === "j" || event.key === "k") {
        event.preventDefault();
        step(event.key === "j" ? 1 : -1);
      }
    }
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  });
  return (
    <div className="sticky top-2 z-10 flex flex-wrap items-center gap-2 rounded-xl border bg-card p-3 text-sm">
      <Button
        size="sm"
        variant="outline"
        disabled={!items.length || current === 0}
        onClick={() => step(-1)}
      >
        K 上一条
      </Button>
      <Button
        size="sm"
        variant="outline"
        disabled={!items.length || current === items.length - 1}
        onClick={() => step(1)}
      >
        J 下一条
      </Button>
      {current < 0 ? (
        "本页试听峰值前后各 8 秒"
      ) : (
        <>
          <Link className="underline" to={`/review/${active}`}>
            审片 #{active}
          </Link>
          <audio
            controls
            autoPlay
            ref={releaseOnUnmount}
            onError={(event) => {
              if (event.currentTarget.hasAttribute("src"))
                toast.error("试听失败，请在审片详情核对原片和边界");
            }}
            key={active}
            aria-label="峰值试听"
            src={`/review/api/${active}/preview?peak=true&t=${encodeURIComponent(text(items[current].preview_start) + text(items[current].preview_end))}`}
          />
          <Button size="sm" variant="ghost" onClick={() => setActive(null)}>
            停止试听
          </Button>
        </>
      )}
    </div>
  );
}

export function MergeAdjacent({
  parents,
  clear,
}: {
  parents: Row[];
  clear: () => void;
}) {
  const action = useAction();
  const [operation] = useState(operationId);
  const session = number(parents[0]?.session_id);
  if (
    parents.length < 2 ||
    parents.length > 16 ||
    !session ||
    parents.some((item) => item.session_id !== session)
  )
    return null;
  return (
    <ConfirmButton
      title="合并为新的待审片段？"
      description="仅限同一场次中重叠或间隔不超过 8 秒的片段。保留原候选和审核记录。"
      disabled={action.isPending}
      onConfirm={async () => {
        await action.mutateAsync({
          path: `/api/sessions/${session}/editorial-selections`,
          body: {
            action: "merge",
            adjacent_only: true,
            operation_id: operation,
            parents: parents.map((item) => item.id),
            reason: "审片分流合并相邻片段",
          },
          success: "已生成合并候选，请在待审核队列查看",
        });
        clear();
      }}
    >
      合并相邻片段
    </ConfirmButton>
  );
}
