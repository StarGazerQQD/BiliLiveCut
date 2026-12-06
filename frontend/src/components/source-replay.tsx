import { useState } from "react";
import { useApi } from "@/api/client";
import type { components } from "@/api/schema";
import { SourceLocationButton } from "@/components/source-location";
import { time } from "@/lib/data";

const roles: Record<string, string> = {
  target: "本段原文",
  history: "前文",
  following: "后文解歧",
  memory: "压缩记忆引用",
};
const states = {
  available: "可回看原片",
  transcript_only: "仅有转写",
  unavailable: "来源不可用",
  ambiguous: "原片归属待确认",
};
type Mode = "current" | "as_of" | "corrected";

export function SourceReplayPanel({
  session,
  segment,
}: {
  session: number;
  segment: number;
}) {
  const [opened, setOpened] = useState(false);
  const [mode, setMode] = useState<Mode>("current");
  const [date, setDate] = useState("");
  const stamp = date ? new Date(date) : null;
  const valid = stamp !== null && Number.isFinite(stamp.getTime());
  const query = new URLSearchParams({ mode });
  if (mode !== "current" && valid) query.set("at", stamp.toISOString());
  const result = useApi<components["schemas"]["SourceReplay"]>(
    `/api/sessions/${session}/segments/${segment}/evidence?${query}`,
    false,
    opened && (mode === "current" || valid),
  );
  const data = result.data;
  return (
    <details
      onToggle={(event) => setOpened(event.currentTarget.open)}
      className="mt-3 text-sm"
    >
      <summary className="cursor-pointer font-medium">来源与版本</summary>
      {opened && (
        <div className="mt-2 space-y-3">
          <label>
            查看方式{" "}
            <select
              value={mode}
              onChange={(event) => setMode(event.target.value as Mode)}
            >
              <option value="current">当前记录</option>
              <option value="as_of">按当时信息回放</option>
              <option value="corrected">用后来纠正的原文复盘</option>
            </select>
          </label>
          {mode !== "current" && (
            <label className="block">
              回放时点（本地时间）{" "}
              <input
                type="datetime-local"
                step="1"
                value={date}
                onChange={(event) => setDate(event.target.value)}
              />
            </label>
          )}
          {result.isFetching && <p>正在读取来源…</p>}
          {result.error && (
            <p role="alert">来源读取失败：{result.error.message}</p>
          )}
          {data && (
            <div className="space-y-2">
              {data.selected ? (
                <p>
                  转写第 {data.selected.sequence} 版 ·{" "}
                  {data.selected.address.uploader || "主播未知"} ·{" "}
                  {data.selected.available_at
                    ? time(data.selected.available_at)
                    : "可用时间未知"}
                </p>
              ) : (
                <p>该时点没有可核对的转写。</p>
              )}
              {data.frozen ? (
                <p>
                  当时保存的摘要 · {time(data.frozen.available_at)}
                  <br />
                  {data.frozen.summary}
                  <br />
                  摘要实际引用 {data.consumed_roots.length}{" "}
                  项独立来源，当前所选版本包含 {data.evidence_roots.length} 项。
                </p>
              ) : (
                <p>该视图没有已保存的摘要输入记录。</p>
              )}
              {data.sources.map((source, index) => (
                <div
                  className="rounded border p-2"
                  key={`${source.role}-${source.segment_id}-${index}`}
                >
                  <p>
                    {roles[source.role] ?? source.role} · 分段{" "}
                    {source.segment_id} · {states[source.state]}
                  </p>
                  {source.consumed && (
                    <p>摘要使用第 {source.consumed.sequence} 版</p>
                  )}
                  {source.selected && (
                    <>
                      <p className="whitespace-pre-wrap">
                        第 {source.selected.sequence} 版 ·{" "}
                        {source.selected.text ?? "已撤回"}
                      </p>
                      <details className="mt-1">
                        <summary>原始归属与提示依据</summary>
                        <p className="break-all">
                          素材库 {source.selected.address.library ?? "未知"} ·
                          原场次 {source.selected.address.session ?? "未知"} ·
                          原分段 {source.selected.address.segment}
                        </p>
                        {source.selected.prompt && (
                          <p>识别提示：{source.selected.prompt}</p>
                        )}
                        {Object.entries(source.selected.hint_sources ?? {}).map(
                          ([term, roots]) => (
                            <p key={term} className="break-all">
                              热词「{term}」参考的留言：{roots.join("、")}
                            </p>
                          ),
                        )}
                        {source.selected.correction_sources?.length ? (
                          <p className="break-all">
                            人工校正引用的留言：
                            {source.selected.correction_sources.join("、")}
                          </p>
                        ) : null}
                      </details>
                    </>
                  )}
                  {source.location && (
                    <SourceLocationButton value={source.location} />
                  )}
                </div>
              ))}
              {data.revisions.length > 1 && (
                <details>
                  <summary>修订记录（{data.revisions.length}）</summary>
                  <ol>
                    {data.revisions.map((revision) => (
                      <li key={revision.id}>
                        第 {revision.sequence} 版 ·{" "}
                        {revision.actor || revision.engine || "来源未记录"} ·{" "}
                        {revision.available_at
                          ? time(revision.available_at)
                          : "可用时间未知"}
                        <br />
                        {revision.text ?? "已撤回"}
                      </li>
                    ))}
                  </ol>
                </details>
              )}
            </div>
          )}
        </div>
      )}
    </details>
  );
}
