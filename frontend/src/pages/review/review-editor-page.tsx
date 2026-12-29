import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, CheckCheck, Save, ShieldCheck, Undo2 } from "lucide-react";
import { EditorialBack } from "@/components/editorial-navigation";
import { send, useAction, useApi, type Row } from "@/api/client";
import { useAuth } from "@/api/auth";
import { useDraft } from "@/lib/drafts";
import { validateSignedOffset } from "@/lib/form-validation";
import {
  duration,
  number,
  obj,
  rows,
  sessionSource,
  text,
  time,
} from "@/lib/data";
import {
  ConfirmButton,
  DetailList,
  FormField,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { EditorialResult } from "@/components/editorial-result";
import { ModelOutputs } from "@/components/model-outputs";
import { SourceLocationButton } from "@/components/source-location";
import { decisions, Evidence } from "./shared";

export function ReviewPage() {
  const params = useParams();
  return <ReviewEditor key={params.id} />;
}

function presetReasons(decision: unknown) {
  if (["not_exciting", "rejected"].includes(String(decision)))
    return ["纯读答谢", "挂机背景音乐", "片段过碎，缺少上下文"];
  if (
    ["approved_solo", "approved_collection", "in_collection"].includes(
      String(decision),
    )
  )
    return ["铺垫和结尾完整", "互动清晰", "讲解完整"];
  return [];
}

function ReviewEditor() {
  const { id = "" } = useParams();
  const path = `/review/api/${id}`;
  const query = useApi<Row>(path, 10000);
  const auth = useAuth();
  const navigate = useNavigate();
  const action = useAction();
  const cache = useQueryClient();
  const data = obj(query.data);
  const candidate = obj(data.candidate);
  const [search] = useSearchParams();
  const flash = search.get("flash") === "1";
  const flashVersion = text(candidate.flash_revision, "");
  const [submitted, setSubmitted] = useState("");
  const boundary = obj(data.boundary);
  const start = text(boundary.adjusted_start_ts || candidate.start_ts, "");
  const end = text(boundary.adjusted_end_ts || candidate.end_ts, "");
  const revision =
    start && end ? new URLSearchParams({ start, end }).toString() : "";
  const adjusted =
    (start && start !== candidate.start_ts) ||
    (end && end !== candidate.end_ts);
  const preview = text(data.preview_url, `${path}/preview`);
  const media = adjusted ? preview : text(data.media_url, preview);
  const suffix = revision ? `?${revision}` : "";
  const waveformParams = new URLSearchParams(revision);
  const clipId = media.match(/^\/api\/clips\/(\d+)\/video$/)?.[1];
  if (clipId) waveformParams.set("clip_id", clipId);
  const waveform = useApi<Row>(
    `${path}/waveform${waveformParams.size ? `?${waveformParams}` : ""}`,
    false,
    !!query.data,
  );
  const workflow = obj(data.workflow);
  const claim = obj(workflow.claim);
  const serverDraft = obj(workflow.draft);
  const draft = useDraft<Row>(`review-${id}`, {
    decision: serverDraft.decision || "hold",
    reason: serverDraft.reason || "",
    goal: serverDraft.goal || "",
  });
  const video = useRef<HTMLVideoElement>(null);
  const [side, setSide] = useState("both");
  const [adjust, setAdjust] = useState("3");
  const { valid: validAdjustment, value: adjustment } = validateSignedOffset(
    adjust,
    900,
  );
  const owned = claim.active && claim.claimed_by === obj(data.viewer).actor;
  const disabled = action.isPending || !owned || !auth.authenticated;
  async function write(actionSuffix: string, body?: unknown, method = "POST") {
    await action.mutateAsync({ path: `${path}/${actionSuffix}`, method, body });
    await query.refetch();
  }
  useEffect(() => {
    function keyboard(event: KeyboardEvent) {
      if (
        !auth.authenticated ||
        event.ctrlKey ||
        event.metaKey ||
        event.altKey ||
        (event.target instanceof HTMLElement &&
          (event.target.matches(
            "input,textarea,select,button,a,[contenteditable]",
          ) ||
            event.target.closest('summary,[role="dialog"]')))
      )
        return;
      const mediaEl = video.current;
      if (!mediaEl) return;
      switch (event.key.toLowerCase()) {
        case " ":
        case "k":
          event.preventDefault();
          if (mediaEl.paused) void mediaEl.play().catch(() => {});
          else mediaEl.pause();
          break;
        case "j":
        case "arrowleft":
          event.preventDefault();
          mediaEl.currentTime = Math.max(0, mediaEl.currentTime - 5);
          break;
        case "l":
        case "arrowright":
          event.preventDefault();
          mediaEl.currentTime = Math.min(
            mediaEl.duration || 0,
            mediaEl.currentTime + 5,
          );
          break;
        case "i":
          setSide("start");
          break;
        case "o":
          setSide("end");
          break;
      }
    }
    document.addEventListener("keydown", keyboard);
    return () => document.removeEventListener("keydown", keyboard);
  }, [auth.authenticated]);
  const peaks = Array.isArray(waveform.data?.peaks) ? waveform.data.peaks : [];
  return (
    <Page
      eyebrow="PRODUCE / REVIEW STUDIO"
      title={`审片工作台 · #${id}`}
      description="先观看，再决策。空格 / K 播放暂停，J / L 前后跳转，I / O 选择入点和出点。"
      actions={
        <>
          <Button asChild variant="outline" size="sm">
            <Link to="/review">
              <ArrowLeft className="size-3" />
              返回队列
            </Link>
          </Button>
          <EditorialBack />
          <Refresh refresh={query.refetch} />
          {auth.role === "admin" &&
            auth.authenticated &&
            Number(id) === candidate.id && (
              <ConfirmButton
                title={`删除候选 #${id}？`}
                description="将同时删除关联高光事件、主题关联和阈值反馈，操作无法撤销。已关联成品、渲染版本或活动任务时无法删除。"
                confirm="确认删除"
                destructive
                disabled={!!claim.active || draft.dirty || action.isPending}
                onConfirm={async () => {
                  if (claim.active || draft.dirty || action.isPending)
                    throw new Error("请先处理审核草稿并释放领取。");
                  await send(`/api/candidates/${candidate.id}`, "DELETE");
                  draft.reset();
                  await cache.invalidateQueries({
                    queryKey: ["api"],
                    refetchType: "none",
                  });
                  void navigate("/review", { replace: true });
                }}
              >
                删除候选
              </ConfirmButton>
            )}
          {auth.role === "admin" && Boolean(claim.active || draft.dirty) && (
            <span className="text-xs text-muted-foreground">
              删除前请处理草稿并释放领取。
            </span>
          )}
        </>
      }
    >
      <QueryState query={query}>
        <div className="grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_340px]">
          <div className="space-y-5">
            {!obj(data.viewer).blinded && (
              <>
                <EditorialResult value={data.editorial} />
                {number(candidate.session_id) > 0 && (
                  <ModelOutputs
                    key={id}
                    session={number(candidate.session_id)}
                    candidate={Number(id)}
                    explanationOperation={
                      obj(data.editorial).explanation_operation_id
                    }
                    editorialOperation={
                      obj(data.editorial).editorial_operation_id
                    }
                  />
                )}
              </>
            )}
            {flash && Number(id) === candidate.id && (
              <section className="space-y-3 rounded-xl border bg-card p-4">
                <h2 className="font-semibold">高能快报 · 峰值预览</h2>
                <video
                  aria-label="峰值预览"
                  key={flashVersion + revision}
                  src={preview + "?peak=true&" + revision}
                  controls
                  playsInline
                  preload="metadata"
                  className="aspect-video w-full rounded-lg bg-black"
                />
                {submitted ? (
                  <p role="status">
                    闪切投稿已受理，请在后台作业与投稿记录中核对结果。
                  </p>
                ) : auth.authenticated &&
                  auth.role === "admin" &&
                  flashVersion ? (
                  <ConfirmButton
                    key={flashVersion}
                    title="确认闪切投稿？"
                    description="将批准该候选，按上方峰值前后各 8 秒与当前审核范围的交集出片，生成文案并直接向 B 站投稿。执行中无法取消。"
                    confirm="确认闪切投稿"
                    disabled={
                      action.isPending ||
                      draft.dirty ||
                      Boolean(claim.active && !owned)
                    }
                    onConfirm={async () => {
                      await write("flash", { revision: flashVersion });
                      setSubmitted(flashVersion);
                    }}
                  >
                    闪切投稿
                  </ConfirmButton>
                ) : (
                  <p className="text-sm">
                    当前仅可预览。管理员可在直播期间确认待审或自动批准的高分候选。已进入渲染队列或已有成片时，请查看作业和投稿记录。
                  </p>
                )}
                <p className="text-sm text-muted-foreground">
                  下方为完整审片区，常规审核与闪切分开操作。
                </p>
              </section>
            )}
            <div className="overflow-hidden rounded-2xl border bg-slate-950">
              <video
                key={media + suffix}
                ref={video}
                src={media === preview ? media + suffix : media}
                controls
                preload="metadata"
                className="aspect-video w-full"
              />
              <div className="flex items-center justify-between px-5 py-3 text-xs text-slate-400">
                <span>
                  场次 #{text(candidate.session_id)} ·{" "}
                  {sessionSource(candidate)} · 候选 #{id}
                </span>
                <span>
                  {duration(
                    (Date.parse(
                      text(
                        obj(data.boundary).adjusted_end_ts || candidate.end_ts,
                      ),
                    ) -
                      Date.parse(
                        text(
                          obj(data.boundary).adjusted_start_ts ||
                            candidate.start_ts,
                        ),
                      )) /
                      1000,
                  )}
                </span>
              </div>
            </div>
            {auth.role === "admin" && candidate.session_id != null && (
              <Button asChild variant="outline">
                <Link
                  state={{ editorialOrigin: "候选审片" }}
                  to={`/sessions?session=${Number(candidate.session_id)}&candidate=${id}`}
                >
                  打开候选多段剪辑草稿
                </Link>
              </Button>
            )}
            {data.source_location !== undefined && (
              <SourceLocationButton
                value={data.source_location}
                restricted={
                  obj(data.viewer).role !== "admin" || auth.role === "reviewer"
                }
              />
            )}
            <Card className="gap-0 py-0">
              <CardContent className="p-5">
                <h2 className="mb-4 text-sm font-semibold">音频波形</h2>
                <QueryState query={waveform}>
                  {peaks.length ? (
                    <svg
                      viewBox={`0 0 ${peaks.length} 64`}
                      preserveAspectRatio="none"
                      className="h-20 w-full cursor-crosshair text-primary"
                      role="img"
                      aria-label="音频波形，点击跳转播放"
                      onClick={(event) => {
                        if (video.current) {
                          const rect =
                            event.currentTarget.getBoundingClientRect();
                          if (!rect.width) return;
                          const mediaDuration = video.current.duration;
                          const length =
                            Number.isFinite(mediaDuration) && mediaDuration > 0
                              ? mediaDuration
                              : number(waveform.data?.duration_s);
                          video.current.currentTime =
                            Math.min(
                              1,
                              Math.max(
                                0,
                                (event.clientX - rect.left) / rect.width,
                              ),
                            ) * length;
                        }
                      }}
                    >
                      {peaks.map((peak, index) => (
                        <line
                          key={index}
                          x1={index}
                          x2={index}
                          y1={32 - Math.abs(number(peak)) * 30}
                          y2={32 + Math.abs(number(peak)) * 30}
                          stroke="currentColor"
                          strokeWidth="0.65"
                        />
                      ))}
                    </svg>
                  ) : (
                    <p className="text-xs text-muted-foreground">
                      {text(waveform.data?.error, "当前媒体没有可用的波形数据")}
                    </p>
                  )}
                </QueryState>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="space-y-4">
                <h2 className="text-sm font-semibold">剪辑边界</h2>
                <DetailList
                  values={[
                    {
                      label: "入点",
                      value: time(
                        obj(data.boundary).adjusted_start_ts ||
                          candidate.start_ts,
                      ),
                    },
                    {
                      label: "出点",
                      value: time(
                        obj(data.boundary).adjusted_end_ts || candidate.end_ts,
                      ),
                    },
                  ]}
                />
                <div className="flex flex-wrap gap-2">
                  <select
                    className="native-select w-28"
                    aria-label="调整边界"
                    value={side}
                    onChange={(event) => setSide(event.target.value)}
                  >
                    <option value="start">入点 I</option>
                    <option value="end">出点 O</option>
                    <option value="both">整体平移</option>
                  </select>
                  <input
                    className="native-select w-24"
                    aria-label="调整秒数"
                    type="number"
                    min={-900}
                    max={900}
                    step="0.1"
                    value={adjust}
                    onChange={(event) => setAdjust(event.target.value)}
                    aria-invalid={!validAdjustment}
                  />
                  <Button
                    variant="outline"
                    disabled={disabled || !validAdjustment}
                    onClick={() =>
                      void write("adjust", {
                        side,
                        adjust_s: adjustment,
                        reason: draft.value.reason,
                        goal: draft.value.goal,
                      }).catch(() => {})
                    }
                  >
                    移动 {adjust} 秒
                  </Button>
                  {[3, 5, 10, 30].map((seconds) => (
                    <Button
                      key={seconds}
                      variant="ghost"
                      size="sm"
                      disabled={disabled}
                      onClick={() =>
                        void write("adjust", {
                          side,
                          adjust_s: side === "start" ? -seconds : seconds,
                          reason: draft.value.reason,
                          goal: draft.value.goal,
                        }).catch(() => {})
                      }
                    >
                      扩展 {seconds}s
                    </Button>
                  ))}
                </div>
                <div className="flex gap-2">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={disabled || !workflow.can_undo}
                    onClick={() => void write("undo").catch(() => {})}
                  >
                    <Undo2 className="size-3" />
                    撤销最近操作
                  </Button>
                  <ConfirmButton
                    title="重新渲染当前边界？"
                    description="提交后台渲染任务，进度可在任务队列查看。"
                    disabled={disabled}
                    onConfirm={() => write("rerender")}
                  >
                    重新渲染
                  </ConfirmButton>
                </div>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="space-y-4">
                <h2 className="font-semibold">转写上下文</h2>
                <Evidence value={data.transcript} />
              </CardContent>
            </Card>
            <details className="rounded-2xl border bg-card p-5">
              <summary className="cursor-pointer text-sm font-semibold">
                弹幕证据与热度
              </summary>
              <div className="mt-4 space-y-4">
                <Evidence value={data.danmaku_buckets} />
                <Evidence value={data.danmaku_window} />
              </div>
            </details>
            {!obj(data.viewer).blinded && (
              <details className="rounded-2xl border bg-card p-5">
                <summary className="cursor-pointer text-sm font-semibold">
                  评分解释与来源信号
                </summary>
                <div className="mt-4 space-y-4">
                  <Evidence value={data.score_breakdown} />
                  <Evidence value={data.danmaku_explain} />
                  <Evidence value={data.features} />
                </div>
              </details>
            )}
          </div>
          <aside className="space-y-5 xl:sticky xl:top-24">
            <Card>
              <CardContent className="space-y-5">
                <div className="flex items-center justify-between">
                  <h2 className="font-semibold">审核决定</h2>
                  <ShieldCheck className="size-4 text-primary" />
                </div>
                <Status value={candidate.review_status || candidate.status} />
                {obj(data.viewer).blinded ? (
                  <Badge variant="outline">盲审 · 评分已隐藏</Badge>
                ) : null}
                <div className="rounded-xl bg-muted/60 p-3 text-xs leading-6">
                  {claim.active
                    ? `${claim.claimed_by} 已领取 · 到期 ${time(claim.claim_expires_at)}`
                    : "当前候选尚未领取"}
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant={owned ? "outline" : "default"}
                    size="sm"
                    disabled={action.isPending}
                    onClick={() =>
                      void write("claim", { force: false }).catch(() => {})
                    }
                  >
                    {owned ? "续期领取" : "领取审核"}
                  </Button>
                  {Boolean(owned) && (
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={action.isPending}
                      onClick={() => void write("release").catch(() => {})}
                    >
                      释放
                    </Button>
                  )}
                  {Boolean(claim.active && !owned && auth.role === "admin") && (
                    <ConfirmButton
                      title="强制接管此候选？"
                      description="当前审核员会失去修改权限。"
                      onConfirm={() => write("claim", { force: true })}
                    >
                      强制接管
                    </ConfirmButton>
                  )}
                </div>
                <FormField
                  field={{
                    name: "decision",
                    label: "审核结论",
                    options: decisions.map(([value, label]) => ({
                      value,
                      label,
                    })),
                  }}
                  value={draft.value.decision}
                  disabled={disabled}
                  onChange={(next) =>
                    draft.update({
                      ...draft.value,
                      decision: next,
                      reason:
                        presetReasons(draft.value.decision).includes(
                          String(draft.value.reason),
                        ) &&
                        !presetReasons(next).includes(
                          String(draft.value.reason),
                        )
                          ? ""
                          : draft.value.reason,
                    })
                  }
                />
                <FormField
                  field={{
                    name: "goal",
                    label: "本次编辑目标",
                  }}
                  value={draft.value.goal}
                  disabled={disabled}
                  onChange={(next) =>
                    draft.update({ ...draft.value, goal: next })
                  }
                />
                <div className="flex flex-wrap gap-1">
                  {presetReasons(draft.value.decision).map((value) => (
                    <Button
                      type="button"
                      key={value}
                      size="sm"
                      variant={
                        draft.value.reason === value ? "default" : "outline"
                      }
                      disabled={disabled}
                      onClick={() =>
                        draft.update({ ...draft.value, reason: value })
                      }
                    >
                      {value}
                    </Button>
                  ))}
                </div>
                <FormField
                  field={{
                    name: "reason",
                    label: "审核备注",
                    type: "textarea",
                    description:
                      "可先保存草稿。开启本地审片反馈后，提交固定原因或调整边界会生成待确认的房间反馈。",
                  }}
                  value={draft.value.reason}
                  disabled={disabled}
                  onChange={(next) =>
                    draft.update({ ...draft.value, reason: next })
                  }
                />
                <Button
                  className="w-full"
                  variant="outline"
                  disabled={disabled}
                  onClick={() =>
                    void write("draft", draft.value, "PUT")
                      .then(() => draft.reset())
                      .catch(() => {})
                  }
                >
                  <Save className="size-3" />
                  保存审核草稿
                </Button>
                <ConfirmButton
                  title="提交当前审核决定？"
                  description="通过独立成片会提交渲染；其他决定会按对应审核规则保存。"
                  disabled={disabled}
                  onConfirm={async () => {
                    await write("review", draft.value);
                    draft.reset();
                    await cache.invalidateQueries({ queryKey: ["api"] });
                  }}
                >
                  <CheckCheck className="size-3" />
                  提交审核
                </ConfirmButton>
                {draft.dirty && (
                  <div className="flex flex-wrap gap-2">
                    <p className="w-full text-xs text-amber-600">
                      有未提交的审核草稿
                    </p>
                    <ConfirmButton
                      title="放弃本地草稿？"
                      description="仅清除当前候选未提交的改动，保留服务器上的审核草稿。"
                      confirm="确认放弃"
                      disabled={!auth.authenticated || action.isPending}
                      onConfirm={async () => draft.reset()}
                    >
                      放弃本地草稿
                    </ConfirmButton>
                    {Boolean(owned) && (
                      <ConfirmButton
                        title="释放领取并放弃本地草稿？"
                        description="释放成功后清除未提交的改动，保留服务器上的审核草稿。"
                        confirm="确认释放并放弃"
                        disabled={disabled}
                        onConfirm={async () => {
                          await write("release");
                          draft.reset();
                        }}
                      >
                        释放并放弃本地草稿
                      </ConfirmButton>
                    )}
                  </div>
                )}
              </CardContent>
            </Card>
            <Card>
              <CardContent className="space-y-3">
                <h2 className="text-sm font-semibold">相邻候选</h2>
                {[
                  ...rows(data.prev_candidates),
                  ...rows(data.next_candidates),
                ].map((entry) => (
                  <Button
                    key={text(entry.id)}
                    asChild
                    variant="ghost"
                    className="w-full justify-start"
                  >
                    <Link to={`/review/${entry.id}`}>
                      候选 #{text(entry.id)}
                    </Link>
                  </Button>
                ))}
                <Evidence value={data.existing_clips} />
              </CardContent>
            </Card>
          </aside>
        </div>
      </QueryState>
    </Page>
  );
}

export default ReviewPage;
