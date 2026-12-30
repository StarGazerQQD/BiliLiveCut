import { obj, text } from "@/lib/data";
import { type Schemas } from "@/api/client";
import { OutputBody } from "./model-outputs";

const executionLabels: Record<string, string> = {
  recording: "录制结束后生成整场总结",
  waiting: "等待转写与分析完成",
  pending: "等待生成或继续处理",
  generating: "正在生成或核验总结",
  unconfigured: "请在模型设置中启用整场总结路由，待处理请求会继续。",
  failed: "本次总结执行未完成",
  ready: "整场总结已完成",
  archived: "从原库恢复的历史总结",
};

const verificationLabels: Record<string, string> = {
  not_run: "尚未开始核验",
  pending: "等待核验",
  verifying: "核验中",
  verified: "核验通过",
  needs_review: "存在待复核内容",
  failed: "核验执行失败",
};

export function SessionSummary({ value }: { value: unknown }) {
  const summary = obj(value);
  const verification = obj(summary.verification);
  const ready = summary.status === "ready";
  const archived = summary.status === "archived";
  const verified = ready && verification.status === "verified";
  const body = ready || archived ? summary.summary : summary.draft_summary;
  const bodyLabel = archived
    ? "历史总结正文"
    : verified
      ? "已核验总结"
      : ready
        ? "总结正文"
        : "总结草稿";
  const error = text(verification.error || summary.error, "");
  const issues = (
    Array.isArray(verification.issues) ? verification.issues : []
  ) as Schemas["OutputIssue"][];
  const total = Number(verification.total_nodes || 0);
  const chapters = Array.isArray(summary.chapters)
    ? summary.chapters.map(obj)
    : [];
  const timeline = text(summary.chapter_timeline, "");
  return (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground" role="status">
        {executionLabels[text(summary.status)] || "尚无整场总结"}
        {summary.status === "pending" && summary.message
          ? ` · ${text(summary.message)}`
          : null}
      </p>
      {ready && summary.needs_regeneration === true && (
        <p className="text-sm text-muted-foreground">
          当前总结仍按原分章设置展示。要应用新设置，请手动重新生成整场总结，可能产生模型费用。
        </p>
      )}
      <div className="text-sm">
        <span>事实核验：</span>
        <span>
          {archived
            ? "重建后未重新核验"
            : verificationLabels[text(verification.status)] ||
              (ready ? "核验状态未知" : "尚未开始核验")}
        </span>
        {total > 0 && (
          <span className="ml-2 text-muted-foreground">
            {Number(verification.completed_nodes || 0)} / {total} 个节点
          </span>
        )}
      </div>
      {!ready &&
        !archived &&
        typeof summary.summary === "string" &&
        summary.summary.trim() && (
          <article aria-label="当前采用的总结">
            <p className="mb-2 text-sm font-medium">当前采用的总结</p>
            <p className="whitespace-pre-wrap text-sm leading-7">
              {summary.summary}
            </p>
          </article>
        )}
      {chapters.length > 0 && (
        <details>
          <summary>当前采用的小时章节（{chapters.length}）</summary>
          <p>
            各章节依据原文核验，全场总纲依据已核验章节综合。人工编辑的章节保持独立。
          </p>
          {timeline ? (
            <>
              <p>首章为零点，保留录制间隔。发布剪辑版前请核对时间。</p>
              <a
                className="underline"
                download="chapters.txt"
                href={
                  "data:text/plain;charset=utf-8," +
                  encodeURIComponent(timeline)
                }
              >
                导出章节时间轴
              </a>
              <pre className="whitespace-pre-wrap">{timeline}</pre>
            </>
          ) : (
            <p>时间依据不完整，无法导出时间轴。</p>
          )}
          {chapters.map((chapter, index) => (
            <article key={index} className="my-3">
              <h4>
                第 {index + 1} 章 · {text(chapter.title)}
              </h4>
              <p className="whitespace-pre-wrap">{text(chapter.summary)}</p>
            </article>
          ))}
        </details>
      )}
      {!ready && typeof summary.draft_chapter === "number" && (
        <p>以下为第 {summary.draft_chapter} 章草稿，全场总纲尚未完成。</p>
      )}
      {typeof body === "string" && body.trim() && (
        <article aria-label={bodyLabel}>
          <p className="mb-2 text-sm font-medium">
            {archived
              ? "历史总结正文"
              : verified
                ? "已核验总结"
                : ready
                  ? "总结正文（核验状态未知）"
                  : "总结草稿（尚未通过核验）"}
          </p>
          {!ready && !archived && issues.length ? (
            <OutputBody
              body={body}
              issues={issues}
              summary={summary.draft_parsed !== false}
            />
          ) : (
            <p className="whitespace-pre-wrap text-sm leading-7">{body}</p>
          )}
        </article>
      )}
      {error && (
        <p
          className="whitespace-pre-wrap text-sm text-destructive"
          role="alert"
        >
          {error}
        </p>
      )}
    </div>
  );
}
