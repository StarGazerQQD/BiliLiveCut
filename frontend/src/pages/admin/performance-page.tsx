import { useMemo, useState } from "react";
import { Link } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { Cpu, Gauge, ShieldAlert, Zap } from "lucide-react";
import { toast } from "sonner";
import {
  ApiError,
  typedRequest,
  useApi,
  type Row,
  type Schemas,
} from "@/api/client";
import { useDraft } from "@/lib/drafts";
import { parseBoundedNumber } from "@/lib/form-validation";
import {
  FormField,
  Page,
  QueryState,
  Refresh,
  Stat,
  type FieldSpec,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";

type ProfileId = Schemas["PerformanceGovernorView"]["configured_profile"];

const profileCards: {
  id: ProfileId;
  label: string;
  tagline: string;
  detail: string;
}[] = [
  {
    id: "eco",
    label: "省电共存（Eco）",
    tagline: "同机游戏 / OBS 推流 / 前台工作首选",
    detail:
      "约 25% CPU 线程预算、硬件编码串行 1 路、ASR 单批微休眠节流、空闲模型提前卸载归还显存，进程优先级自动避让。",
  },
  {
    id: "balanced",
    label: "均衡模式（Balanced）",
    tagline: "日常录制与后台切片兼顾（推荐）",
    detail:
      "约 50% CPU 线程预算，默认硬件编码 1 路、ASR 批大小 4、GPU 占空比 85%，录制期间默认切换至省电档。",
  },
  {
    id: "turbo",
    label: "全速吞吐（Turbo）",
    tagline: "主机空闲或离线录播批量追赶",
    detail:
      "充分释放本机多核原生线程池、多路硬件编码与大批量 ASR 满占空比吞吐，适合下播后快速出片。",
  },
  {
    id: "custom",
    label: "自定义细调（Custom）",
    tagline: "按硬件拓扑逐项指定线程与占空比",
    detail:
      "手动覆盖 CPU / FFmpeg 线程、NVENC/QSV/AMF 并发槽位、ASR 批大小、GPU 占空比与 OS 进程调度优先级。",
  },
];

const fineFields: FieldSpec[] = [
  {
    name: "performance_auto_eco_on_recording",
    label: "直播录制期间自动退避至省电档",
    type: "boolean",
    description:
      "开启后，只要存在活动直播录制任务，后台转写与切片自动退避至 Eco 预算，杜绝抢占推流/录流带宽与磁盘 I/O。",
  },
  {
    name: "performance_process_priority",
    label: "后台推理/转码子进程调度优先级",
    options: [
      { value: "auto", label: "随档位自动调节（推荐）" },
      { value: "idle", label: "低优先级 / 空闲（Idle）" },
      { value: "below_normal", label: "低于标准（Below Normal）" },
      { value: "normal", label: "标准优先级（Normal）" },
    ],
  },
  {
    name: "performance_max_cpu_threads",
    label: "CPU / Rust 原生线程池上限（0 为随档位自动）",
    type: "number",
    step: 1,
    min: 0,
    max: 256,
  },
  {
    name: "performance_ffmpeg_threads",
    label: "单任务 FFmpeg 编解码线程数（0 为随档位自动）",
    type: "number",
    step: 1,
    min: 0,
    max: 128,
  },
  {
    name: "performance_hw_encode_concurrency",
    label: "硬件编码器并发上限（0 为随档位自动）",
    type: "number",
    step: 1,
    min: 0,
    max: 8,
    description:
      "约束 NVENC / QSV / AMF 同时编码路数，防止消费级显卡会话溢出。",
  },
  {
    name: "performance_asr_batch_size",
    label: "本地 ASR 推理批大小（0 为随档位自动）",
    type: "number",
    step: 1,
    min: 0,
    max: 32,
  },
  {
    name: "performance_gpu_duty_cycle_pct",
    label: "本地推理 GPU 占空比百分比（0 为随档位自动，10–100）",
    type: "number",
    step: 1,
    min: 0,
    max: 100,
    description:
      "低于 100% 时在批次之间插入按耗时比例计算的微休眠，让出显卡时间片。",
  },
];

const priorityLabels: Record<string, string> = {
  idle: "Idle（最低避让）",
  below_normal: "Below Normal（后台避让）",
  normal: "Normal（标准）",
};

export function PerformancePage() {
  const statusQuery = useApi("/api/settings/performance", 5000);
  const configQuery = useApi("/api/settings/configuration", false);
  const cache = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const serverDefaults = useMemo<Row>(() => {
    const map: Row = {
      performance_profile: "balanced",
      performance_auto_eco_on_recording: true,
      performance_process_priority: "auto",
      performance_max_cpu_threads: 0,
      performance_ffmpeg_threads: 0,
      performance_hw_encode_concurrency: 0,
      performance_asr_batch_size: 0,
      performance_gpu_duty_cycle_pct: 0,
    };
    for (const field of configQuery.data?.fields ?? []) {
      if (field.key.startsWith("performance_")) {
        map[field.key] = field.value ?? field.default;
      }
    }
    return map;
  }, [configQuery.data]);

  const draft = useDraft("performance-governor", {
    revision: configQuery.data?.revision,
    original: serverDefaults,
    values: serverDefaults,
  });
  const currentValues = draft.value.values;
  const canEdit = !busy && !configQuery.isError && draft.value.revision != null;
  const latest = configQuery.data?.revision;
  const newer =
    draft.dirty &&
    typeof latest === "number" &&
    draft.value.revision != null &&
    latest > draft.value.revision;
  function keepEdits() {
    if (!canEdit || !newer || configQuery.isFetching) return;
    const values = { ...serverDefaults };
    for (const [key, value] of Object.entries(currentValues)) {
      const original = draft.value.original[key];
      if (value === original) continue;
      if (
        typeof original === "number" &&
        typeof value === "string" &&
        value.trim() &&
        Number(value) === original
      )
        continue;
      values[key] = value;
    }
    draft.update({ revision: latest, original: serverDefaults, values });
    setError("");
    toast.info("已采用最新版本号，核对修改后再保存。");
  }
  function update(values: Row) {
    draft.update({ ...draft.value, values });
  }
  const selectedProfile = String(
    currentValues.performance_profile || "balanced",
  ) as ProfileId;
  const governor = statusQuery.data;

  async function save() {
    if (!canEdit || draft.value.revision == null) return;
    setBusy(true);
    setError("");
    try {
      const duty = parseBoundedNumber(
        currentValues.performance_gpu_duty_cycle_pct ?? 0,
        {
          label: "GPU 占空比",
          integer: true,
          min: 0,
          max: 100,
        },
      );
      if (duty !== 0 && duty < 10) {
        throw new Error("GPU 占空比必须为 0（自动）或 10–100 之间的整数");
      }
      const values = {
        performance_profile: selectedProfile,
        performance_auto_eco_on_recording: Boolean(
          currentValues.performance_auto_eco_on_recording,
        ),
        performance_process_priority: String(
          currentValues.performance_process_priority || "auto",
        ),
        performance_max_cpu_threads: parseBoundedNumber(
          currentValues.performance_max_cpu_threads ?? 0,
          { label: "CPU 线程上限", integer: true, min: 0, max: 256 },
        ),
        performance_ffmpeg_threads: parseBoundedNumber(
          currentValues.performance_ffmpeg_threads ?? 0,
          { label: "FFmpeg 线程数", integer: true, min: 0, max: 128 },
        ),
        performance_hw_encode_concurrency: parseBoundedNumber(
          currentValues.performance_hw_encode_concurrency ?? 0,
          { label: "硬件编码并发上限", integer: true, min: 0, max: 8 },
        ),
        performance_asr_batch_size: parseBoundedNumber(
          currentValues.performance_asr_batch_size ?? 0,
          { label: "ASR 批大小", integer: true, min: 0, max: 32 },
        ),
        performance_gpu_duty_cycle_pct: duty,
      };
      const changes = Object.fromEntries(
        Object.entries(values).filter(
          ([key, value]) => value !== draft.value.original[key],
        ),
      );
      if (!Object.keys(changes).length) {
        draft.reset();
        return;
      }
      await typedRequest("/api/settings/configuration", "patch", {
        body: {
          revision: draft.value.revision,
          values: changes,
          clear: [],
          reset: [],
        },
      });
      draft.reset();
      await Promise.all([
        statusQuery.refetch(),
        configQuery.refetch(),
        cache.invalidateQueries({ queryKey: ["api"] }),
      ]);
      toast.success("性能与硬件资源预算已实时生效");
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) {
        await configQuery.refetch();
      }
      setError(reason instanceof Error ? reason.message : "保存失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Page
      eyebrow="PREFERENCES / HARDWARE GOVERNOR"
      title="性能与硬件占用调节"
      description="动态约束 Rust 原生并行核、FFmpeg 转码、硬件编码会话与本地 GPU/ONNX 转写占空比，确保主机在同机游戏、OBS 推流或直播录制时流畅共存。"
      actions={
        <>
          <Refresh
            refresh={() => {
              void statusQuery.refetch();
              void configQuery.refetch();
            }}
            busy={statusQuery.isFetching || configQuery.isFetching}
          />
          <Button asChild variant="outline" size="sm">
            <Link to="/settings">返回设置中心</Link>
          </Button>
        </>
      }
    >
      <QueryState query={statusQuery}>
        {governor && (
          <div className="space-y-4">
            {governor.recording_backoff_active && (
              <div
                role="status"
                className="flex flex-wrap items-center gap-3 rounded-2xl border border-amber-300/60 bg-amber-50/70 px-5 py-3.5 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
              >
                <ShieldAlert className="size-4 shrink-0" />
                <span>
                  检测到活动直播录制正在进行，资源节流器已自动退避至{" "}
                  <strong>{governor.effective_profile.toUpperCase()}</strong>{" "}
                  省电预算以保护录流稳定性。
                </span>
              </div>
            )}
            <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
              <Stat
                label="当前生效档位"
                value={governor.effective_profile.toUpperCase()}
                hint={`配置档位：${governor.configured_profile.toUpperCase()} · 优先级：${priorityLabels[governor.process_priority] ?? governor.process_priority}`}
                icon={<Gauge className="size-4 text-primary" />}
              />
              <Stat
                label="CPU / Rust 原生线程"
                value={`${governor.cpu_threads} / ${governor.host_cpu_count}`}
                hint={`Rust 池上限 ${governor.native_max_threads} · FFmpeg ${governor.ffmpeg_threads} 线程/任务`}
                icon={<Cpu className="size-4 text-primary" />}
              />
              <Stat
                label="硬件编码并发槽位"
                value={`${governor.hw_encode_in_use} / ${governor.hw_encode_concurrency}`}
                hint={
                  governor.prefer_single_pass_variants
                    ? "已启用单次解码多变体并发直出"
                    : "按单变体顺序输出"
                }
                icon={<Zap className="size-4 text-primary" />}
              />
              <Stat
                label="ASR 批大小与 GPU 占空比"
                value={`${governor.asr_batch_size} 批 · ${governor.gpu_duty_cycle_pct}%`}
                hint={`空闲模型卸载上限 ${governor.idle_model_unload_cap_s} 秒`}
                icon={<Zap className="size-4 text-primary" />}
              />
            </div>
          </div>
        )}
      </QueryState>

      <QueryState query={configQuery}>
        <div className="space-y-6">
          <div className="grid gap-4 md:grid-cols-2">
            {profileCards.map((item) => {
              const active = selectedProfile === item.id;
              return (
                <button
                  type="button"
                  key={item.id}
                  aria-pressed={active}
                  disabled={!canEdit}
                  onClick={() =>
                    update({
                      ...currentValues,
                      performance_profile: item.id,
                    })
                  }
                  className={cn(
                    "flex flex-col items-start gap-2 rounded-2xl border bg-card p-5 text-left transition",
                    active
                      ? "border-primary ring-2 ring-primary/20"
                      : "hover:border-primary/40",
                  )}
                >
                  <div className="flex w-full items-center justify-between gap-2">
                    <span className="font-semibold">{item.label}</span>
                    {active && <Badge>已选档位</Badge>}
                  </div>
                  <span className="text-xs font-medium text-primary">
                    {item.tagline}
                  </span>
                  <p className="text-xs leading-6 text-muted-foreground">
                    {item.detail}
                  </p>
                </button>
              );
            })}
          </div>

          <Card>
            <CardContent className="space-y-5 p-6">
              <div>
                <h2 className="font-semibold">细粒度资源配额与共存避让</h2>
                <p className="mt-1 text-xs leading-6 text-muted-foreground">
                  数值填 0
                  表示跟随上方所选档位自动计算；在「自定义细调」或任意档位下填写正整数均可精确封顶对应硬件资源。保存后热更新生效，无需重启服务。
                </p>
              </div>
              <fieldset
                disabled={!canEdit}
                className="grid gap-4 md:grid-cols-2"
              >
                {fineFields.map((field) => (
                  <FormField
                    key={field.name}
                    field={field}
                    value={currentValues[field.name]}
                    onChange={(next) =>
                      update({
                        ...currentValues,
                        [field.name]: next,
                      })
                    }
                  />
                ))}
              </fieldset>
              {configQuery.isError && (
                <p role="alert">配置读取失败，请刷新后再试。</p>
              )}
              {newer && (
                <div className="space-y-2">
                  <p role="status">
                    其他页面已更新配置。可保留改动并读取其余字段的最新值，也可以放弃修改。
                  </p>
                  <Button
                    type="button"
                    variant="outline"
                    disabled={!canEdit || configQuery.isFetching}
                    onClick={keepEdits}
                  >
                    采用最新版本号并保留当前草稿
                  </Button>
                </div>
              )}
              {error && (
                <p role="alert" className="error-panel text-sm">
                  {error}；未保存的修改草稿已保留。
                </p>
              )}
              <div className="flex flex-wrap items-center gap-3 border-t pt-4">
                <Button
                  disabled={!canEdit || !draft.dirty}
                  onClick={() => void save()}
                >
                  保存性能设置
                </Button>
                {draft.dirty && (
                  <Button
                    type="button"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => {
                      draft.reset();
                      setError("");
                    }}
                  >
                    放弃未保存修改
                  </Button>
                )}
              </div>
            </CardContent>
          </Card>
        </div>
      </QueryState>
    </Page>
  );
}

export default PerformancePage;
