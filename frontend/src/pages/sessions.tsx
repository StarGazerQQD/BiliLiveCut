import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { Clock3, Sparkles } from "lucide-react";
import { useAction, useApi } from "@/api/client";
import { useBackgroundJob } from "@/components/background-job";
import { EditorialResult } from "@/components/editorial-result";
import { EditorialSelection } from "@/components/editorial-selection";
import { EditorialReanalysis } from "@/components/editorial-reanalysis";
import { EvaluationLab } from "@/components/evaluation-lab";
import { SingingStream } from "@/components/singing-stream";
import { SessionSummary } from "@/components/session-summary";
import { ModelOutputs } from "@/components/model-outputs";
import { SessionDirectoryButton } from "@/components/session-directories";
import { SessionInteractions } from "@/components/session-interactions";
import { EditorialBack } from "@/components/editorial-navigation";
import { SessionHistory } from "@/components/session-history";
import { SessionChapters } from "@/components/session-chapters";
import { NarrativeEditor } from "@/components/narrative-editor";
import { ReanalysisVersions } from "@/components/reanalysis-versions";
import { SourceLocationButton } from "@/components/source-location";
import {
  obj,
  rows,
  text,
  number,
  time,
  duration,
  sessionSource,
} from "@/lib/data";
import {
  Page,
  QueryState,
  Empty,
  Refresh,
  Status,
  ConfirmButton,
  DetailList,
} from "@/components/workbench";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Evidence } from "./review";
import { SessionPicker } from "./library";

const variantLabels: Record<string, string> = {
  single: "单段高光",
  full_context: "完整上下文",
  subtitled: "字幕版",
  no_subtitles: "无语音字幕版",
  archive: "归档版",
  compressed: "投稿压制版",
  collection_chapter: "合集章节",
};

function EventVariants({ eventId }: { eventId: number }) {
  const [open, setOpen] = useState(false);
  const query = useApi(`/api/events/${eventId}/variants`, false, open);
  const variants = rows(query.data);
  return (
    <details
      className="mt-4"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary className="cursor-pointer text-sm font-medium">
        成片版本 · 事件 #{eventId}
      </summary>
      {open && (
        <QueryState query={query}>
          <div className="mt-3 space-y-3">
            <Refresh refresh={query.refetch} busy={query.isFetching} />
            {!variants.length && (
              <p className="text-sm text-muted-foreground">
                此事件尚无成片版本
              </p>
            )}
            {variants.map((variant) => (
              <div
                className="space-y-2 rounded-xl border p-3"
                key={text(variant.id)}
              >
                <div className="flex flex-wrap items-center gap-2 text-sm">
                  {variantLabels[text(variant.variant_type)] ??
                    text(variant.variant_type)}
                  <Badge variant="outline">
                    版本 {text(variant.version_number)}
                  </Badge>
                  <Status value={variant.render_status} />
                </div>
                <DetailList
                  values={[
                    { label: "分辨率", value: text(variant.resolution) },
                    {
                      label: "时长",
                      value:
                        variant.duration_s == null
                          ? "未记录"
                          : duration(variant.duration_s),
                    },
                    {
                      label: "语音字幕",
                      value: variant.has_subtitles ? "有" : "无",
                    },
                    { label: "生成时间", value: time(variant.created_at) },
                    { label: "文件位置", value: text(variant.file_path) },
                    { label: "文件哈希", value: text(variant.file_hash) },
                  ]}
                />
              </div>
            ))}
          </div>
        </QueryState>
      )}
    </details>
  );
}

export function SessionsPage() {
  const [params, setParams] = useSearchParams();
  const queryClient = useQueryClient();
  const session = params.get("session") || "";
  const [rejected, setRejected] = useState(false);
  const query = useApi(
    `/api/sessions/timeline?limit=100${params.get("room") ? `&room_db_id=${params.get("room")}` : ""}${session ? `&session_id=${session}` : ""}`,
    10000,
  );
  const detail = useApi(
    `/api/sessions/${session}/timeline?include_rejected=${rejected}`,
    10000,
    !!session,
  );
  const titles = useApi(`/api/sessions/${session}/titles`, false, !!session);
  const action = useAction();
  const cluster = useBackgroundJob(
    `/api/sessions/${session}/cluster`,
    "主题聚类",
  );
  const data = obj(detail.data);
  const info = obj(data.session);
  function selectSession(value: string) {
    const next = new URLSearchParams(params);
    next.delete("interaction");
    next.delete("candidate");
    if (value) next.set("session", value);
    else next.delete("session");
    setParams(next);
  }
  return (
    <Page
      eyebrow="ANALYZE / MOMENTS"
      title="场次时间线"
      description="从整场内容回看热点、语义证据与候选。热度高的时刻，也需要结合上下文判断。"
      actions={
        <>
          <SessionPicker value={session} onChange={selectSession} />
          <Refresh
            refresh={() => {
              void query.refetch();
              if (session) {
                void detail.refetch();
                void queryClient.invalidateQueries({
                  predicate: ({ queryKey }) =>
                    queryKey[0] === "api" &&
                    typeof queryKey[1] === "string" &&
                    queryKey[1].startsWith(
                      `/api/sessions/${session}/model-outputs?`,
                    ),
                });
              }
            }}
          />
        </>
      }
    >
      <EditorialBack />
      {!session && <SessionHistory />}
      {!session ? (
        <QueryState query={query}>
          {rows(query.data).length ? (
            <div className="grid gap-4 md:grid-cols-2">
              {rows(query.data).map((entry) => {
                const id = entry.session_id || entry.id;
                return (
                  <Card key={text(id)} className="gap-0 py-0 shadow-none">
                    <CardContent className="space-y-4 p-6">
                      <div className="flex items-start justify-between gap-4">
                        <span className="grid size-11 place-items-center rounded-xl bg-primary/8 text-primary">
                          <Clock3 className="size-5" />
                        </span>
                        <Status
                          value={entry.processing_state || entry.status}
                        />
                      </div>
                      <h2 className="font-semibold">
                        {text(
                          entry.session_title || entry.title,
                          `场次 #${id}`,
                        )}
                      </h2>
                      <p className="text-sm text-muted-foreground">
                        {sessionSource(entry)}
                      </p>
                      <p className="text-xs text-muted-foreground">
                        {time(entry.started_at, "GMT+8")} · 时长{" "}
                        {duration(entry.duration_s)}
                      </p>
                      <div className="flex gap-2">
                        <Badge variant="secondary">
                          {number(entry.candidate_count)} 个候选
                        </Badge>
                        <Badge variant="outline">
                          {number(entry.hotspot_count || entry.timeline_count)}{" "}
                          个热点
                        </Badge>
                      </div>
                      <Button
                        variant="outline"
                        className="w-full"
                        onClick={() => selectSession(String(id))}
                      >
                        查看场次时间线
                      </Button>
                      <SessionDirectoryButton sessionId={String(id)} />
                    </CardContent>
                  </Card>
                );
              })}
            </div>
          ) : (
            <Empty
              title="还没有场次时间线"
              description="完成一场录制或导入视频，并运行高光分析。"
            />
          )}
        </QueryState>
      ) : (
        <>
          <Button variant="ghost" onClick={() => selectSession("")}>
            ← 返回全部场次
          </Button>
          <QueryState query={detail}>
            <Card>
              <CardContent className="space-y-5">
                <div className="flex flex-wrap justify-between gap-3">
                  <div>
                    <h2 className="text-lg font-semibold">
                      {text(
                        info.session_title || info.title,
                        `场次 #${session}`,
                      )}
                    </h2>
                    <p className="mt-1 text-sm text-muted-foreground">
                      {sessionSource(info)}
                    </p>
                    <p className="mt-2 text-xs text-muted-foreground">
                      {time(info.started_at, "GMT+8")} · 时长{" "}
                      {duration(info.duration_s)}
                    </p>
                  </div>
                  <Status value={info.processing_state || info.status} />
                </div>
                <DetailList
                  values={[
                    {
                      label: "可见热点",
                      value: number(obj(data.counts).visible),
                    },
                    {
                      label: "已拒绝",
                      value: number(obj(data.counts).rejected),
                    },
                  ]}
                />
                <div className="flex flex-wrap gap-2">
                  <SessionDirectoryButton key={session} sessionId={session} />
                  <ConfirmButton
                    title="重新生成整场总结？"
                    description="将提交后台总结任务。"
                    onConfirm={() =>
                      action.mutateAsync({
                        path: `/api/sessions/${session}/timeline-summary`,
                      })
                    }
                  >
                    生成整场总结
                  </ConfirmButton>
                  <ConfirmButton
                    title="重新分析场次？"
                    description="使用现有转写重新运行分析，会消耗计算或大模型调用资源。"
                    onConfirm={() =>
                      action.mutateAsync({
                        path: `/api/sessions/${session}/reanalyze`,
                        body: { reason: "manual", retranscribe: false },
                      })
                    }
                  >
                    重新分析
                  </ConfirmButton>
                  <ConfirmButton
                    title="重新转写并分析？"
                    description="会重新处理整场媒体，耗时较长。已有登录凭据和原始媒体不会删除。"
                    onConfirm={() =>
                      action.mutateAsync({
                        path: `/api/sessions/${session}/reanalyze`,
                        body: { reason: "manual", retranscribe: true },
                      })
                    }
                  >
                    重新转写并分析
                  </ConfirmButton>
                  <ConfirmButton
                    title="按主题聚类候选？"
                    description="后端将为本场候选生成主题分组。"
                    disabled={cluster.busy}
                    onConfirm={() => cluster.submit()}
                  >
                    主题聚类
                  </ConfirmButton>
                  {cluster.feedback}
                  <Button variant="ghost" asChild>
                    <Link
                      state={{ editorialOrigin: "场次时间线" }}
                      to={`/transcripts?session=${session}`}
                    >
                      查看转写
                    </Link>
                  </Button>
                  <Button variant="ghost" asChild>
                    <Link
                      state={{ editorialOrigin: "场次时间线" }}
                      to={`/knowledge?scope=session&session_id=${session}`}
                    >
                      本场知识
                    </Link>
                  </Button>
                </div>
              </CardContent>
            </Card>
            <EditorialReanalysis key={session} sessionId={Number(session)} />
            <EvaluationLab key={"lab:" + session} sid={Number(session)} />
            <SingingStream key={"singing:" + session} sid={Number(session)} />
            <ModelOutputs
              key={"outputs:" + session}
              session={Number(session)}
            />
            <ReanalysisVersions
              key={"versions:" + session}
              sid={Number(session)}
            />
            <SessionChapters
              key={"chapters:" + session}
              sid={Number(session)}
            />
            <EditorialSelection
              key={"selection:" + session}
              session={Number(session)}
            />
            <NarrativeEditor
              key={"narrative:" + session + ":" + params.get("candidate")}
              sid={Number(session)}
              candidate={Number(params.get("candidate")) || undefined}
            />
            <SessionInteractions
              key={
                "interactions:" + session + (params.get("interaction") || "")
              }
              sid={Number(session)}
              initial={params.get("interaction")}
            />
            <details className="rounded-2xl border bg-card p-5">
              <summary className="cursor-pointer font-medium">
                整场高光总结
              </summary>
              <div className="mt-4">
                <SessionSummary value={data.whole_session_summary} />
                <ModelOutputs
                  key={session}
                  session={Number(session)}
                  kind="session-summary"
                  target={Number(session)}
                />
              </div>
            </details>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={rejected}
                onChange={(event) => setRejected(event.target.checked)}
              />
              显示已拒绝的事件
            </label>
            {rows(data.points).length ? (
              <div className="relative ml-3 border-l-2 border-primary/15 pl-7">
                {rows(data.points).map((point) => (
                  <article
                    key={text(point.key, `hotspot:${point.hotspot_event_id}`)}
                    className="relative mb-7 rounded-2xl border bg-card p-5"
                  >
                    <span className="absolute top-6 -left-[37px] size-4 rounded-full border-4 border-background bg-primary" />
                    <div className="mb-3 flex flex-wrap items-center gap-2">
                      <Badge variant="secondary">
                        {duration(point.offset_s)}
                      </Badge>
                      <span className="text-xs text-muted-foreground">
                        {point.hotspot_duration_s != null
                          ? `热点跨度 ${duration(point.hotspot_duration_s)}`
                          : `分析范围 ${duration(point.duration_s)}`}
                        {point.clip_duration_s != null
                          ? ` · 实际成片 ${duration(point.clip_duration_s)}`
                          : " · 尚无成片范围"}
                      </span>
                      {point.rejected ? <Status value="rejected" /> : null}
                      {point.candidate_id ? (
                        <Badge variant="outline">
                          候选 #{text(point.candidate_id)}
                        </Badge>
                      ) : null}
                    </div>
                    <h3 className="font-semibold">
                      {text(point.title, "热点事件")}
                    </h3>
                    <p className="mt-3 text-sm leading-7 text-muted-foreground">
                      {text(point.summary)}
                    </p>
                    <div className="mt-4 flex flex-wrap gap-2">
                      {Array.isArray(point.source_signals)
                        ? point.source_signals.map((signal) => (
                            <Badge key={String(signal)} variant="outline">
                              {text(signal)}
                            </Badge>
                          ))
                        : null}
                      <span className="ml-auto text-xs text-muted-foreground">
                        热度{" "}
                        {point.heat_score == null
                          ? "未知"
                          : number(point.heat_score).toFixed(2)}{" "}
                        · 候选排序分{" "}
                        {point.clip_score == null
                          ? "未知"
                          : number(point.clip_score).toFixed(2)}
                      </span>
                    </div>
                    <div className="mt-4">
                      <EditorialResult
                        value={point.editorial}
                        heading={false}
                      />
                      {number(point.hotspot_event_id ?? point.segment_id) >
                        0 && (
                        <ModelOutputs
                          session={Number(session)}
                          kind={point.hotspot_event_id ? "hotspot" : "segment"}
                          target={number(
                            point.hotspot_event_id ?? point.segment_id,
                          )}
                          explanationOperation={
                            obj(point.editorial).explanation_operation_id
                          }
                          editorialOperation={
                            obj(point.editorial).editorial_operation_id
                          }
                        />
                      )}
                    </div>
                    {point.source_location !== undefined && (
                      <SourceLocationButton value={point.source_location} />
                    )}
                    {point.candidate_id ? (
                      <Button asChild size="sm" className="mt-4">
                        <Link
                          state={{ editorialOrigin: "场次时间线" }}
                          to={`/review/${point.candidate_id}`}
                        >
                          <Sparkles className="size-3" />
                          打开审片
                        </Link>
                      </Button>
                    ) : null}
                    {number(point.event_id) > 0 && (
                      <EventVariants
                        key={number(point.event_id)}
                        eventId={number(point.event_id)}
                      />
                    )}
                    <details className="mt-4">
                      <summary className="cursor-pointer text-xs text-muted-foreground">
                        弹幕与来源证据
                      </summary>
                      <div className="mt-3 space-y-3">
                        <Evidence value={point.representative_danmaku} />
                        <Evidence value={point.provenance} />
                      </div>
                    </details>
                  </article>
                ))}
              </div>
            ) : (
              <Empty
                title="这场还没有热点事件"
                description="可以检查分析任务和转写结果，或手动重新分析。"
              />
            )}
            <details className="rounded-2xl border bg-card p-5">
              <summary className="cursor-pointer text-sm font-medium">
                直播标题变化
              </summary>
              <div className="mt-4">
                <QueryState query={titles}>
                  <Evidence value={titles.data} />
                </QueryState>
              </div>
            </details>
          </QueryState>
        </>
      )}
    </Page>
  );
}
