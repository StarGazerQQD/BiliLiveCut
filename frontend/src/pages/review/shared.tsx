import { statusLabels } from "@/lib/status";

export const decisions = [
  ["approved_solo", "独立成片"],
  ["approved_collection", "合集候选"],
  ["in_collection", "加入合集"],
  ["maybe_topic", "可能属于主题"],
  ["hold", "保留待定"],
  ["not_exciting", "不够精彩"],
  ["insufficient_context", "上下文不足"],
  ["start_too_late", "开头截晚"],
  ["end_too_early", "结尾截早"],
  ["duplicate_content", "内容重复"],
  ["subtitle_error", "字幕错误"],
  ["visual_issue", "画面异常"],
  ["sensitive", "涉及敏感内容"],
  ["rejected", "拒绝"],
];

const evidenceLabels: Record<string, string> = {
  state: "状态",
  status: "状态",
  text: "内容",
  language: "语言",
  actor: "操作者",
  action: "操作",
  reason: "原因",
  summary: "摘要",
  title: "标题",
  error: "错误",
  detail: "详情",
  count: "数量",
  total: "合计",
  completed: "已完成",
  failed: "失败",
  in_progress: "进行中",
  queued: "排队",
  id: "编号",
  session_id: "场次",
  candidate_id: "候选",
  created_at: "创建时间",
  updated_at: "更新时间",
  model: "模型",
  models: "模型",
  backend: "引擎",
  duration_s: "时长（秒）",
  calls: "调用次数",
  elapsed_s: "耗时（秒）",
  label: "项目",
  value: "数值",
  weight: "权重",
  contribution: "贡献",
  claimed_by: "领取人",
  score: "评分",
  threshold: "阈值",
  sample_count: "样本数",
  recommended_threshold: "推荐阈值",
  peaks: "峰值",
  enabled: "已启用",
  running: "正在运行",
  t: "时间",
  keywords: "关键词",
  chapters: "章节",
  points: "高光片段",
  segments: "媒体分段",
  progress: "进度",
  message: "说明",
  details: "详情",
  available: "可用",
  memory_mb: "内存（MB）",
  pid: "进程",
  source: "来源",
  by_stage: "阶段统计",
  oldest_wait_s: "最久等待（秒）",
  last_error: "最近错误",
};

function SpeakerTurns({ turns }: { turns: unknown }) {
  if (!Array.isArray(turns) || !turns.length) return null;
  return (
    <div aria-label="说话人时间轴" className="flex flex-wrap gap-2 text-xs">
      {turns.map((turn, index) => {
        if (
          !turn ||
          typeof turn.label !== "string" ||
          !Number.isFinite(turn.start) ||
          !Number.isFinite(turn.end)
        )
          return null;
        const color =
          turn.speaker === "host"
            ? "bg-amber-100 text-amber-950"
            : turn.speaker === "game_audio"
              ? "bg-slate-200 text-slate-950"
              : ["guest_1", "guest_3", "guest_5", "guest_7"].includes(
                    turn.speaker,
                  )
                ? "bg-cyan-100 text-cyan-950"
                : "bg-violet-100 text-violet-950";
        return (
          <span key={index} className={"rounded px-2 py-1 " + color}>
            分段 {turn.segment_id} · {turn.label} {turn.start.toFixed(1)}–
            {turn.end.toFixed(1)} 秒
          </span>
        );
      })}
      <span className="text-muted-foreground">
        声纹估计，匿名编号仅在当前分段有效。
      </span>
    </div>
  );
}

export function Evidence({ value }: { value: unknown }) {
  if (value === null || value === undefined)
    return <span className="text-xs text-muted-foreground">暂无数据</span>;
  if (Array.isArray(value))
    return value.length ? (
      <div className="space-y-2">
        {value.map((entry, index) => (
          <div key={index} className="rounded-lg bg-muted/45 px-3 py-2">
            <Evidence value={entry} />
          </div>
        ))}
      </div>
    ) : (
      <span className="text-xs text-muted-foreground">暂无数据</span>
    );
  if (
    typeof value === "object" &&
    "text" in value &&
    typeof value.text === "string"
  )
    return (
      <div className="space-y-3">
        {"speaker_turns" in value && (
          <SpeakerTurns turns={value.speaker_turns} />
        )}
        <p className="whitespace-pre-wrap text-sm leading-8">
          {value.text || "当前没有语音文本"}
        </p>
        {"language" in value && (
          <span className="text-xs text-muted-foreground">
            语言：{String(value.language || "未标注")}
          </span>
        )}
      </div>
    );
  if (typeof value === "object")
    return (
      <dl className="space-y-2">
        {Object.entries(value).map(([key, item]) => (
          <div key={key} className="flex flex-wrap gap-2 text-xs leading-5">
            <dt className="min-w-24 text-muted-foreground">
              {evidenceLabels[key] ||
                statusLabels[key] ||
                key.replaceAll("_", " ")}
            </dt>
            <dd className="min-w-0 flex-1 break-words">
              {typeof item === "object" ? (
                <Evidence value={item} />
              ) : (
                String(item ?? "—")
              )}
            </dd>
          </div>
        ))}
      </dl>
    );
  return (
    <p className="whitespace-pre-wrap text-sm leading-7">{String(value)}</p>
  );
}
