import { useState } from "react";
import { useApi, type Schemas } from "@/api/client";
import { QueryState } from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { time } from "@/lib/data";

type Output = Schemas["ModelOutput"];
type Issue = Schemas["OutputIssue"];
type Location = (string | number)[];
type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

const stages: Record<string, string> = {
  explanation: "事件解释",
  explanation_generation: "事件解释草稿",
  review: "编辑初判",
  grounding: "事实核验",
  context_review: "补充上下文判断",
  fixed_review: "成片复核",
  context_compaction: "前文摘要",
  summary_verification: "总结事实核验",
  summary_revision: "总结修订",
  summary_generation: "总结生成",
  chapter_generation: "章节生成",
  chapter_summary: "章节总结",
  segment_summary: "分段总结",
  session_summary: "整场总结",
};
const states = {
  validated: "通过校验",
  needs_review: "待复核",
  no_body: "本次未生成正文",
};

function position(path: Location) {
  if (
    path[0] === "summary" &&
    path[1] === "characters" &&
    typeof path[2] === "number" &&
    typeof path[3] === "number"
  )
    return `正文第 ${path[2] + 1}–${path[3]} 字符`;
  return path.length
    ? path
        .map((part) => (typeof part === "number" ? `第 ${part + 1} 项` : part))
        .join(" › ")
    : "全文";
}

function Issues({
  issues,
  noBody = false,
}: {
  issues: Issue[];
  noBody?: boolean;
}) {
  return (
    issues.length > 0 && (
      <ul aria-label="校验问题" className="space-y-1 text-sm">
        {issues.map((issue, index) => (
          <li key={index}>
            <strong>
              {issue.status === "resolved"
                ? "重试后已通过"
                : noBody || issue.location?.length
                  ? "待复核"
                  : "全文待复核"}
            </strong>
            {" · "}
            {position(issue.location ?? [])}
            {" · "}
            {issue.reason}
          </li>
        ))}
      </ul>
    )
  );
}

function Content({
  value,
  issues,
  path = [],
}: {
  value: Json;
  issues: Issue[];
  path?: Location;
}) {
  const entries: [string | number, Json][] = Array.isArray(value)
    ? value.map((item, i) => [i, item])
    : value !== null && typeof value === "object"
      ? Object.entries(value)
      : [];
  const here = issues.filter(
    (issue) => !entries.some(([key]) => key === issue.location?.[path.length]),
  );
  return (
    <div className="space-y-1">
      <Issues issues={here} />
      {entries.length ? (
        <dl className="space-y-2">
          {entries.map(([key, item]) => (
            <div className="border-l pl-3" key={key}>
              <dt className="font-medium">
                {typeof key === "number" ? `第 ${key + 1} 项` : key}
              </dt>
              <dd>
                <Content
                  value={item}
                  path={[...path, key]}
                  issues={issues.filter(
                    (i) => i.location?.[path.length] === key,
                  )}
                />
              </dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="whitespace-pre-wrap break-words">
          {typeof value === "string" ? value : JSON.stringify(value)}
        </p>
      )}
    </div>
  );
}

function fullyFlagged(value: Json, paths: Location[]): boolean {
  if (paths.some((path) => path.length === 0)) return true;
  if (!paths.length || value === null || typeof value !== "object")
    return false;
  const entries: [string | number, Json][] = Array.isArray(value)
    ? value.map((item, index) => [index, item])
    : Object.entries(value);
  return entries.every(([key, item]) =>
    fullyFlagged(
      item,
      paths.filter((path) => path[0] === key).map((path) => path.slice(1)),
    ),
  );
}

export function OutputBody({
  body,
  issues,
  summary = false,
}: {
  body: string | null;
  issues: Issue[];
  summary?: boolean;
}) {
  if (body === null) return <Issues issues={issues} noBody />;
  if (summary && issues.some((i) => i.location?.[1] === "characters")) {
    const characters = Array.from(body);
    const ranges = issues.flatMap((issue) => {
      const [field, unit, start, end] = issue.location ?? [];
      return field === "summary" &&
        unit === "characters" &&
        typeof start === "number" &&
        typeof end === "number" &&
        Number.isInteger(start) &&
        Number.isInteger(end) &&
        start >= 0 &&
        start < end &&
        end <= characters.length
        ? [{ start, end, issue }]
        : [];
    });
    const stops = [
      ...new Set([
        0,
        ...ranges.flatMap((r) => [r.start, r.end]),
        characters.length,
      ]),
    ].sort((a, b) => a - b);
    const fullReview = stops
      .slice(1)
      .every((end, index) =>
        ranges.some(
          (r) =>
            r.start <= stops[index] &&
            end <= r.end &&
            r.issue.status !== "resolved",
        ),
      );
    return (
      <div>
        {fullReview && <p className="font-medium">全文待复核</p>}
        <Issues
          issues={issues.filter((i) => !ranges.some((r) => r.issue === i))}
        />
        {stops.slice(1).map((end, index) => {
          const start = stops[index];
          return (
            <div key={start} className="whitespace-pre-wrap">
              {characters.slice(start, end).join("")}
              <Issues
                issues={ranges.filter((r) => r.end === end).map((r) => r.issue)}
              />
            </div>
          );
        })}
      </div>
    );
  }
  const cannotLocate =
    issues.some((issue) => issue.status !== "resolved") &&
    issues
      .filter((issue) => issue.status !== "resolved")
      .every((issue) => !issue.location?.length);
  const value = summary || cannotLocate ? body : displayBody(body);
  const pending = issues.filter((i) => i.status !== "resolved");
  return (
    <>
      {!cannotLocate &&
        fullyFlagged(
          value,
          pending.map((i) => i.location ?? []),
        ) && <p className="font-medium">全文待复核</p>}
      <Content value={value} issues={issues} />
      {typeof value !== "string" &&
        issues.some((issue) => issue.status !== "resolved") && (
          <details>
            <summary className="cursor-pointer">原始回复</summary>
            <pre className="whitespace-pre-wrap break-words">{body}</pre>
          </details>
        )}
    </>
  );
}

function displayBody(body: string): Json {
  try {
    const parsed: Json = JSON.parse(body);
    return parsed !== null &&
      typeof parsed === "object" &&
      !Array.isArray(parsed)
      ? parsed
      : body;
  } catch {
    return body;
  }
}

export function ModelOutputs({
  session,
  kind,
  target,
  candidate,
  explanationOperation,
  editorialOperation,
}: {
  session: number;
  candidate?: number;
  explanationOperation?: unknown;
  editorialOperation?: unknown;
  kind?: "hotspot" | "segment" | "segment-summary" | "session-summary";
  target?: number;
}) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const pageSize = 20;
  const params = new URLSearchParams({
    limit: String(pageSize + 1),
    offset: String(offset),
  });
  if (kind) params.set("kind", kind);
  if (target) params.set("target_id", String(target));
  const path = candidate
    ? `/review/api/${candidate}/model-outputs`
    : `/api/sessions/${session}/model-outputs`;
  const query = useApi<Output[]>(`${path}?${params}`, 15000, open);
  const hasNext = (query.data?.length ?? 0) > pageSize;
  return (
    <details
      className="mt-3 rounded-lg border p-3 text-sm"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="cursor-pointer font-medium">
        {kind || candidate ? "校验问题与本次输出" : "本场模型输出与校验问题"}
      </summary>
      {open && (
        <QueryState query={query}>
          {query.data?.slice(0, pageSize).map((item) => (
            <article
              key={`${item.operation_id}:${item.kind}:${item.target_id}:${item.stage}:${item.number}:${item.phase}`}
              className="mt-3 space-y-2 rounded border p-3"
            >
              <h4 className="font-medium">
                {stages[item.stage] || item.stage} ·{" "}
                {item.status === "validated" &&
                [
                  "summary_generation",
                  "chapter_generation",
                  "summary_revision",
                  "explanation_generation",
                ].includes(item.stage)
                  ? "草稿格式校验通过"
                  : states[item.status]}
              </h4>
              <p className="text-xs text-muted-foreground">
                {time(item.created_at)} ·{" "}
                {
                  {
                    hotspot: "热点",
                    segment: "分段",
                    "segment-summary": "分段",
                    "session-summary": "场次",
                  }[item.kind]
                }{" "}
                #{item.target_id} ·{" "}
                {item.phase === "prior_attempt" ? "先前尝试" : "本次最终输出"} ·
                请求 #{item.number}
              </p>
              {item.phase !== "prior_attempt" &&
                item.status === "validated" &&
                item.kind === "hotspot" &&
                item.stage === "explanation" &&
                explanationOperation === item.operation_id && (
                  <p>当前采用的解释</p>
                )}
              {item.phase !== "prior_attempt" &&
                item.status === "validated" &&
                ["review", "context_review", "fixed_review"].includes(
                  item.stage,
                ) &&
                editorialOperation === item.operation_id && (
                  <p>当前采用判断所属操作</p>
                )}
              <OutputBody
                body={item.body}
                issues={item.issues}
                summary={["session_summary", "chapter_summary"].includes(
                  item.stage,
                )}
              />
            </article>
          ))}
          {query.data?.length === 0 && <p>此页没有保存的校验记录。</p>}
          {(offset > 0 || hasNext) && (
            <div className="flex gap-2">
              <Button
                type="button"
                variant="ghost"
                disabled={!offset}
                onClick={() => setOffset(offset - pageSize)}
              >
                上一页
              </Button>
              <Button
                type="button"
                variant="ghost"
                disabled={!hasNext}
                onClick={() => setOffset(offset + pageSize)}
              >
                下一页
              </Button>
            </div>
          )}
        </QueryState>
      )}
    </details>
  );
}
