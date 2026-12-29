import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Download, FileText, Play, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";
import { parsePositiveIntegerList } from "@/lib/form-validation";
import { SourceReplayPanel } from "@/components/source-replay";
import { ModelOutputs } from "@/components/model-outputs";
import {
  precisionLabels,
  SourceLocationButton,
} from "@/components/source-location";
import { send, useAction } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import {
  ConfirmButton,
  Empty,
  FormDialog,
  Page,
  QueryState,
  Refresh,
} from "@/components/workbench";
import { number, obj, rows, text, time } from "@/lib/data";
import {
  download,
  LIBRARY_PAGE_SIZE,
  LibraryBrowser,
  useLibraryState,
} from "./shared";

const summaryLabels: Record<string, string> = {
  ready: "全部成功",
  failed: "全部失败",
  partial_failed: "部分失败",
  waiting_retry: "等待重试",
  pending: "等待转写或处理",
};

export function TranscriptsPage() {
  const library = useLibraryState("transcripts");
  const { query, search } = library;
  const action = useAction();
  const cache = useQueryClient();
  const [preview, setPreview] = useState<number | null>(null);
  useEffect(() => {
    setPreview(null);
  }, [library.session, library.unknown, library.offset, search]);
  const transcripts = rows(query.data).slice(0, LIBRARY_PAGE_SIZE);
  return (
    <Page
      eyebrow="ANALYZE / TRANSCRIPTS"
      title="语音转写"
      description="检查真实转写结果，校正专有名词，必要时为原始分段重新转写。"
      actions={library.scoped ? <Refresh refresh={query.refetch} /> : undefined}
    >
      <div className="flex flex-wrap gap-3">
        <Input
          className="max-w-sm bg-card"
          placeholder="搜索转写内容…"
          value={search}
          onChange={(event) => {
            setPreview(null);
            library.update({ q: event.target.value });
          }}
        />
      </div>
      <LibraryBrowser library={library}>
        <QueryState query={query}>
          {transcripts.length ? (
            <div className="space-y-4">
              {transcripts.map((entry, index) => {
                const id = number(entry.id);
                const progress = obj(entry.summary_progress);
                const session = number(entry.session_id);
                const showProgress =
                  session > 0 &&
                  progress.status &&
                  transcripts.findIndex(
                    (row) =>
                      row.session_id === entry.session_id &&
                      row.summary_progress,
                  ) === index;
                const hasContextStatus =
                  entry.summary_status && entry.summary_status !== "legacy";
                const refinementSummary =
                  entry.refinement_summary ||
                  (!hasContextStatus ? entry.summary : null);
                const contextSummary =
                  entry.context_summary === undefined && hasContextStatus
                    ? entry.summary
                    : entry.context_summary;
                return (
                  <Card key={id} className="gap-0 py-0 shadow-none">
                    <CardContent className="p-5">
                      {showProgress ? (
                        <div className="mb-4 flex flex-wrap items-center gap-2 border-b pb-3 text-sm">
                          <span role="status">
                            场次 #{session} 分段摘要 ·{" "}
                            {summaryLabels[text(progress.status)] || "状态未知"}
                          </span>
                          <span>
                            成功 {number(progress.ready)} · 失败{" "}
                            {number(progress.failed)} · 等待重试{" "}
                            {number(progress.retrying)} · 待完成{" "}
                            {number(progress.pending)}
                          </span>
                          {number(progress.preserved) > 0 ? (
                            <span>
                              失败项中有 {number(progress.preserved)}{" "}
                              条沿用上次正文
                            </span>
                          ) : null}
                          {progress.status === "partial_failed" ||
                          progress.status === "failed" ? (
                            <ConfirmButton
                              title={`补做场次 #${session} 的失败摘要？`}
                              description="本次会调用模型处理整场中的失败项，包括当前页以外的分段。前文发生变化时，还会重新生成受影响的后续摘要，可能产生费用。"
                              onConfirm={async () => {
                                const result = await send<{
                                  requested: boolean;
                                }>(
                                  `/api/sessions/${session}/retry-failed-summaries`,
                                  "POST",
                                );
                                if (result.requested)
                                  toast.success("失败摘要已加入补做队列");
                                else
                                  toast.info(
                                    "场次状态已变化，本次没有新增任务",
                                  );
                                await cache.invalidateQueries({
                                  queryKey: ["api"],
                                });
                              }}
                            >
                              补做失败摘要
                            </ConfirmButton>
                          ) : null}
                        </div>
                      ) : null}
                      <div className="mb-4 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                        <FileText className="size-4 text-primary" />
                        <span>
                          {entry.session_id == null
                            ? "未关联场次"
                            : `场次 #${entry.session_id}`}{" "}
                          · 分段
                          {entry.segment_seq == null
                            ? "编号未知"
                            : ` #${number(entry.segment_seq) + 1}`}
                        </span>
                        <Badge variant="outline">
                          {text(entry.backend || entry.primary_backend, "ASR")}
                        </Badge>
                        {entry.language ? (
                          <Badge variant="outline">
                            {text(entry.language)}
                          </Badge>
                        ) : null}
                        {entry.scope === "full_segment" && (
                          <Badge variant="outline">
                            完整分段转写 ·{" "}
                            {precisionLabels[text(entry.timing_precision)] ||
                              precisionLabels.unknown}
                          </Badge>
                        )}
                        {entry.alignment_label ? (
                          <Badge variant="outline">
                            音字对齐 · {text(entry.alignment_label)}
                          </Badge>
                        ) : null}
                        <span className="ml-auto">
                          {time(entry.created_at)}
                        </span>
                      </div>
                      {entry.source_file_name ? (
                        <div className="mb-3 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          <span>源文件：{text(entry.source_file_name)}</span>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() =>
                              void copyText(text(entry.source_file_name))
                                .then(() => toast.success("文件名已复制"))
                                .catch(() => toast.error("无法访问剪贴板"))
                            }
                          >
                            复制文件名
                          </Button>
                          <span>
                            {entry.source_mp4_available
                              ? "支持无损导出 MP4"
                              : "当前格式不支持 TS 转 MP4 导出"}
                          </span>
                        </div>
                      ) : null}
                      <p className="whitespace-pre-wrap text-sm leading-8">
                        {text(
                          entry.text ??
                            entry.manual_text ??
                            entry.corrected_text ??
                            entry.refined_text,
                          "当前分段没有可用语音文本",
                        )}
                      </p>
                      {entry.scope === "full_segment" && (
                        <details className="mt-3 text-sm">
                          <summary className="cursor-pointer">
                            转写来源与校正记录
                          </summary>
                          <dl className="space-y-2 py-2">
                            <dt>原始识别</dt>
                            <dd className="whitespace-pre-wrap">
                              {text(entry.raw_text, "原文未记录")}
                            </dd>
                            {entry.refined_text != null && (
                              <>
                                <dt>模型整理</dt>
                                <dd className="whitespace-pre-wrap">
                                  {text(entry.refined_text)}
                                </dd>
                              </>
                            )}
                            {entry.manual_text != null && (
                              <>
                                <dt>当前人工校正</dt>
                                <dd className="whitespace-pre-wrap">
                                  {text(entry.manual_text)}
                                </dd>
                              </>
                            )}
                          </dl>
                          {rows(entry.corrections).map((item, i) => (
                            <div key={i} className="mt-2 border-l-2 pl-3">
                              <p>
                                {time(item.corrected_at)} ·{" "}
                                {text(item.actor, "校正人未记录")}
                              </p>
                              <p className="whitespace-pre-wrap">
                                修改前：{text(item.original_text, "未记录")}
                              </p>
                              <p className="whitespace-pre-wrap">
                                修改后：{text(item.corrected_text, "未记录")}
                              </p>
                            </div>
                          ))}
                        </details>
                      )}
                      {refinementSummary ? (
                        <div className="mt-4 rounded-xl bg-primary/5 p-4 text-xs leading-6 text-muted-foreground">
                          <p className="font-medium text-foreground">
                            本段转写摘要
                          </p>
                          <p className="whitespace-pre-wrap">
                            {text(refinementSummary)}
                          </p>
                        </div>
                      ) : null}
                      {contextSummary ? (
                        <div className="mt-4 rounded-xl bg-primary/5 p-4 text-xs leading-6 text-muted-foreground">
                          <p className="font-medium text-foreground">
                            连续上下文摘要
                          </p>
                          <p className="whitespace-pre-wrap">
                            {text(contextSummary)}
                          </p>
                        </div>
                      ) : null}
                      {number(entry.session_id) > 0 &&
                        number(entry.segment_id) > 0 && (
                          <>
                            <SourceReplayPanel
                              session={number(entry.session_id)}
                              segment={number(entry.segment_id)}
                            />
                            <ModelOutputs
                              key={number(entry.segment_id)}
                              session={number(entry.session_id)}
                              kind="segment-summary"
                              target={number(entry.segment_id)}
                            />
                          </>
                        )}
                      {hasContextStatus ? (
                        <p className="mt-2 text-xs text-muted-foreground">
                          {entry.summary_status === "ready"
                            ? entry.summary_error
                              ? "本次生成失败，沿用上次分段摘要"
                              : "连续上下文摘要已生成"
                            : entry.summary_status === "archived"
                              ? "从原库恢复的分段摘要"
                              : entry.summary_status === "pending"
                                ? entry.summary_retry_at
                                  ? `分段摘要等待重试 · ${time(entry.summary_retry_at)}`
                                  : entry.summary_error
                                    ? "分段摘要等待重试"
                                    : "分段摘要等待前文或处理"
                                : entry.summary_status === "running"
                                  ? "分段摘要生成中"
                                  : entry.summary_status === "stale"
                                    ? "原文已变化，分段摘要待更新"
                                    : "分段摘要生成失败"}
                          {entry.summary_needs_context
                            ? " · 后文到达后补充理解"
                            : ""}
                          {entry.summary_error
                            ? ` · ${text(entry.summary_error)}`
                            : ""}
                        </p>
                      ) : null}
                      <div className="mt-4 flex flex-wrap items-center gap-2 border-t pt-4">
                        <FormDialog
                          id={`transcript-${id}`}
                          title="校正转写"
                          revisionText={String(
                            entry.source_text ?? entry.text ?? "",
                          )}
                          description="原始 ASR 保留。校正会让旧的整理结果失效，重新分析前请确认文本。"
                          trigger={
                            <Button size="sm" variant="outline">
                              校正文本
                            </Button>
                          }
                          fields={[
                            {
                              name: "corrected_text",
                              label: "校正后的文本",
                              type: "textarea",
                              required: true,
                            },
                            {
                              name: "aliases",
                              label: "学习别名映射",
                              type: "json",
                            },
                            {
                              name: "source_message_ids",
                              label: "参考的本场醒目留言编号（可选，每行一个）",
                              type: "lines",
                            },
                            {
                              name: "scope",
                              label: "纠错适用范围",
                              required: true,
                              options: [
                                { value: "segment", label: "仅本段" },
                                { value: "session", label: "本场词典" },
                                {
                                  value: "creator",
                                  label: "主播词典（按平台账号）",
                                },
                              ],
                            },
                            {
                              name: "reason",
                              label: "校正原因",
                            },
                          ]}
                          initial={{
                            corrected_text:
                              entry.source_text ??
                              entry.manual_text ??
                              entry.text ??
                              "",
                            aliases: {},
                            expected_revision: entry.revision,
                            scope: "segment",
                          }}
                          onSubmit={async (body, draft) => {
                            body.expected_revision = draft.expected_revision;
                            body.source_message_ids = parsePositiveIntegerList(
                              body.source_message_ids,
                              { label: "留言编号", maxItems: 32 },
                            );
                            try {
                              await send(
                                `/api/transcripts/${id}`,
                                "PATCH",
                                body,
                              );
                            } finally {
                              await cache.invalidateQueries({
                                queryKey: ["api"],
                              });
                            }
                          }}
                        />
                        <ConfirmButton
                          title="重新转写这个分段？"
                          description="将撤回本段旧转写及可重建的自动结果，保留原片。即使已关闭自动分析，本段转写后也会继续分析，可能产生模型费用。房间设置不变。"
                          onConfirm={() =>
                            action.mutateAsync({
                              path: `/api/transcripts/${id}/retranscribe`,
                              success: "重新转写任务已提交",
                            })
                          }
                        >
                          <RefreshCw className="size-3" />
                          重新转写
                        </ConfirmButton>
                        {entry.source_location !== undefined ? (
                          <SourceLocationButton value={entry.source_location} />
                        ) : (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={!entry.source_mp4_available}
                            onClick={() =>
                              setPreview(preview === id ? null : id)
                            }
                          >
                            <Play className="size-3" />
                            {preview === id ? "收起原片" : "查看原片"}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={!entry.source_mp4_available}
                          onClick={() =>
                            void download(
                              `/api/transcripts/${id}/source-mp4`,
                              `session_${text(entry.session_id, "unassigned")}_segment_${entry.segment_seq == null ? "unknown" : number(entry.segment_seq) + 1}_${entry.segment_id}.mp4`,
                            ).catch((error: Error) =>
                              toast.error(error.message),
                            )
                          }
                        >
                          <Download className="size-3" />
                          下载原片
                        </Button>
                      </div>
                      {preview === id && (
                        <video
                          className="mt-4 aspect-video w-full rounded-xl bg-black"
                          controls
                          preload="metadata"
                          src={`/api/transcripts/${id}/source-mp4`}
                        />
                      )}
                    </CardContent>
                  </Card>
                );
              })}
            </div>
          ) : (
            <Empty
              title={search ? "没有匹配的转写" : "还没有转写内容"}
              description="录制或导入媒体后，启用分析并准备语音模型，结果将在这里更新。"
            />
          )}
        </QueryState>
      </LibraryBrowser>
    </Page>
  );
}

export default TranscriptsPage;
