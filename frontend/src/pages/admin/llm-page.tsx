import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { FlaskConical, Plus, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { send, useApi, type Row } from "@/api/client";
import { useDraft } from "@/lib/drafts";
import { requestId } from "@/lib/request-id";
import { obj, rows, text } from "@/lib/data";
import {
  Empty,
  FormField,
  Page,
  QueryState,
  serializeFields,
  Status,
  type FieldSpec,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { createLlmProvider, llmPresets } from "@/features/llm-presets";
import { SetupPanel } from "./shared";

const connectionFields: FieldSpec[] = [
  { name: "name", label: "服务名称" },
  {
    name: "base_url",
    label: "API 地址",
    required: true,
    placeholder: "https://api.example.com/v1",
  },
  {
    name: "api_key",
    label: "API 密钥",
    type: "password",
    description:
      "留空保留原密钥；修改地址时必须重新填写或明确清空。无认证的本地服务可留空。",
  },
  { name: "clear_api_key", label: "清除已保存密钥", type: "boolean" },
  { name: "enabled", label: "启用服务", type: "boolean" },
];

const capabilityOptions = [
  { value: "analysis", label: "高光分析" },
  { value: "transcript", label: "转写整理" },
  { value: "trends", label: "热点采集" },
  { value: "summary", label: "整场总结" },
  { value: "copywriting", label: "投稿文案" },
  { value: "asr", label: "远程语音转写" },
];

const routeFields: FieldSpec[] = [
  { name: "name", label: "路由名称", required: true },
  {
    name: "capability",
    label: "业务能力",
    options: capabilityOptions,
    required: true,
  },
  { name: "model", label: "模型名称", required: true },
  { name: "enabled", label: "启用路由", type: "boolean" },
  {
    name: "priority",
    label: "优先级（较小的优先）",
    type: "number",
    step: 1,
    required: true,
  },
  { name: "web_search_param", label: "联网搜索参数" },
  {
    name: "supports_image_input",
    label: "兼容路由支持图片输入",
    type: "boolean",
    description:
      "请按服务商文档确认。官方 DeepSeek 连接按型号识别；画面外发还需开启候选原片画面设置。",
  },
  {
    name: "deepseek_search_enabled",
    label: "DeepSeek 真实搜索",
    type: "boolean",
    description:
      "仅支持 DeepSeek 官方连接。先检索来源再生成，每次搜索单独计入请求预算；关闭时不发送搜索请求。",
  },
  {
    name: "context_window_tokens",
    label: "路由上下文 Token 上限",
    type: "number",
    step: 1,
    min: 1024,
    max: 2097152,
    description:
      "输入与生成共享窗口。留空采用已核实型号容量；自定义模型请依据服务文档填写。",
  },
  {
    name: "max_input_tokens",
    label: "路由输入 Token 上限",
    type: "number",
    step: 1,
    min: 128,
    max: 2097152,
    description: "包含系统说明、素材、模式与修复消息；与共享上下文分别约束。",
  },
  {
    name: "max_output_tokens",
    label: "路由输出 Token 上限",
    type: "number",
    step: 1,
    min: 16,
    max: 2097152,
    description:
      "留空采用型号额度。实际取业务预算、手动限制、型号上限与剩余窗口的较小值；思考计数依服务协议。",
  },
  {
    name: "price_input_per_m",
    label: "每百万输入 Token 价格",
    type: "number",
    min: 0,
  },
  {
    name: "price_cached_input_per_m",
    label: "每百万缓存命中 Token 价格（美元）",
    type: "number",
    min: 0,
    description:
      "留空按统一输入价估算。填写后按回包的命中和未命中数量分别估算。",
  },
  {
    name: "price_output_per_m",
    label: "每百万输出 Token 价格",
    type: "number",
    min: 0,
  },
];

function normalizedModels(view: Row) {
  return {
    revision: view.revision,
    connections: rows(view.connections).map((value) => ({
      id: value.id,
      ...serializeFields(value, connectionFields),
    })),
    routes: rows(view.routes).map((value) => ({
      id: value.id,
      connection_id: value.connection_id,
      context_window_tokens: null,
      max_input_tokens: null,
      max_output_tokens: null,
      price_cached_input_per_m: null,
      ...serializeFields(value, routeFields),
    })),
  };
}

function ModelCapacitySummary({
  route,
  connection,
  capacities,
}: {
  route: Row;
  connection?: Row;
  capacities: Row[];
}) {
  let endpoint = "";
  try {
    const url = new URL(text(connection?.base_url));
    if (
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      !url.search &&
      !url.hash &&
      !url.port
    ) {
      endpoint = `${url.origin}${url.pathname.replace(/\/+$/, "")}`;
    }
  } catch {
    // 编辑中的地址可能尚不完整，保存时由正式契约校验。
  }
  const profile = capacities.find(
    (item) =>
      Array.isArray(item.base_urls) &&
      item.base_urls.includes(endpoint) &&
      Array.isArray(item.models) &&
      item.models.includes(route.model),
  );
  const effective = (name: string) => {
    const values = [route[name], profile?.[name]]
      .filter((value) => value !== null && value !== undefined && value !== "")
      .map(Number)
      .filter((value) => Number.isFinite(value) && value > 0);
    return values.length ? Math.min(...values).toLocaleString() : "未核实";
  };
  return (
    <div
      className="space-y-1 text-xs text-muted-foreground"
      aria-label="模型容量"
    >
      <p>
        上下文：{effective("context_window_tokens")} · 输入：
        {effective("max_input_tokens")} · 输出：{effective("max_output_tokens")}{" "}
        Token
      </p>
      <p>
        文本按 UTF-8
        字节数估算，另计关键帧和协议余量。实际输出还受业务预算和剩余窗口限制。已保存的较小值会保留，清空可恢复自动额度。
      </p>
      <p>
        {profile
          ? text(profile.note)
          : "型号容量未核实。输出留空时使用 4096 token 本地预算，可按当前服务的模型卡填写上限。"}
      </p>
      {profile &&
        Array.isArray(profile.sources) &&
        profile.sources.map((source, index) => (
          <a
            key={String(source)}
            href={String(source)}
            target="_blank"
            rel="noreferrer"
            className="mr-3 underline"
          >
            官方依据 {index + 1}（{text(profile.checked_on)}）
          </a>
        ))}
    </div>
  );
}

function ModelProbeSummary({ diagnostic }: { diagnostic: Row }) {
  const labels: Record<string, string> = {
    accepted: "样本通过",
    rejected: "明确拒绝",
    unknown: "未确认",
    not_sent: "未发送",
  };
  return (
    <div
      aria-label="模型探测诊断"
      className="space-y-1 text-xs text-muted-foreground"
    >
      <p>
        文本：{labels[text(diagnostic.text)] ?? "未确认"} ·{" "}
        {text(diagnostic.structured_protocol)}：
        {labels[text(diagnostic.structured)] ?? "未确认"} · 思考参数请求：
        {labels[text(diagnostic.reasoning_parameter)] ?? "未确认"}
      </p>
      <p>
        实际请求 {text(diagnostic.attempts)} 次 · 输出上限{" "}
        {Array.isArray(diagnostic.output_limits) &&
        diagnostic.output_limits.length
          ? diagnostic.output_limits.join(" / ")
          : "未发送"}{" "}
        token · 费用{" "}
        {diagnostic.estimated_cost_usd == null
          ? "未知"
          : `$${text(diagnostic.estimated_cost_usd)}`}
      </p>
      <p>探测不验证真实搜索、最大上下文、最大输出或思考控制的实际效果。</p>
      <p>
        观察时间：{text(diagnostic.observed_at)} · 请求 ID：
        {Array.isArray(diagnostic.request_ids) && diagnostic.request_ids.length
          ? diagnostic.request_ids.join(" / ")
          : "服务未提供"}
      </p>
    </div>
  );
}

export function LlmPage({
  embedded = false,
  onBusy,
}: { embedded?: boolean; onBusy?: (busy: boolean) => void } = {}) {
  const query = useApi("/api/model-configuration", false);
  const draft = useDraft<Row | null>("model-configuration", null);
  const cache = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [results, setResults] = useState<Row[]>([]);
  const [presetId, setPresetId] = useState("custom");
  const [capability, setCapability] = useState("analysis");
  const [connectionId, setConnectionId] = useState("");
  const preset = llmPresets.find((entry) => entry.id === presetId);
  useEffect(() => {
    onBusy?.(busy);
    return () => onBusy?.(false);
  }, [busy, onBusy]);
  const Frame = embedded ? SetupPanel : Page;
  const view = draft.value ?? obj(query.data);
  const providers: Row[] = rows(view.connections).map((entry) => ({
    api_key: "",
    clear_api_key: false,
    ...entry,
  }));
  const routes = rows(view.routes);
  const pauses = obj(obj(query.data).balance_pauses);
  const paused = rows(obj(query.data).connections).filter(
    (item) => typeof pauses[String(item.id)] === "string",
  );
  async function resume(connection: Row) {
    setBusy(true);
    setError("");
    try {
      await send<Row>("/api/model-configuration/resume", "POST", {
        connection_id: connection.id,
        pause_id: pauses[String(connection.id)],
      });
      toast.success("已解除暂停。请检查任务状态，已超时的摘要需手动补做。");
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      await query.refetch();
      setBusy(false);
    }
  }
  const updateView = (changes: Row) => {
    draft.update({ ...view, ...changes });
    setResults([]);
  };
  const update = (index: number, next: unknown, key: string) =>
    updateView({
      connections: providers.map((row, i) =>
        i === index ? { ...row, [key]: next } : row,
      ),
    });
  async function save(routeId?: string) {
    setBusy(true);
    setError("");
    try {
      const result = await send<Row>(
        routeId ? "/api/model-configuration/test" : "/api/model-configuration",
        routeId ? "POST" : "PUT",
        {
          ...normalizedModels({ ...view, connections: providers }),
          ...(routeId ? { route_id: routeId } : {}),
        },
      );
      if (routeId) {
        setResults([result]);
        if (result.persisted) await query.refetch();
      } else {
        draft.reset();
        await cache.invalidateQueries({ queryKey: ["api"] });
        toast.success("连接与业务路由已保存；新任务使用新配置");
      }
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Frame
      title="模型连接与业务路由"
      description="多个业务可共用一个连接和密钥，各自选择模型与优先级。测试会实际调用指定文本路由并计费，最多两次、每次不超过 4096 token。远程语音转写需要到转写设置中明确选择路由后启用。"
      actions={
        <>
          <Button disabled={busy || !draft.dirty} onClick={() => void save()}>
            保存连接与路由
          </Button>
          <Button
            variant="outline"
            disabled={busy}
            onClick={async () => {
              const result = await query.refetch();
              if (result.data && draft.dirty)
                toast.info(
                  "已读取最新配置，当前草稿与原版本仍保留；如有冲突，请放弃草稿后在最新配置上重新修改，避免覆盖他人的新增路由",
                );
            }}
          >
            读取最新版本
          </Button>
        </>
      }
    >
      <QueryState query={query}>
        <div className="space-y-5">
          {view.source === "legacy" && (
            <p className="text-sm text-muted-foreground">
              已按原有配置生成完整路由预览；保存后开始使用独立路由。原本通用模型已分别用于五项文字业务，热点专用模型保留优先顺序。
            </p>
          )}
          <Card>
            <CardContent className="space-y-4">
              <h2 className="font-medium">添加共享服务连接</h2>
              <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
                <div className="min-w-0 flex-1">
                  <FormField
                    field={{
                      name: "llm_preset",
                      label: "服务商预设",
                      options: [
                        { value: "custom", label: "自定义 OpenAI 兼容服务" },
                        ...llmPresets.map((entry) => ({
                          value: entry.id,
                          label: entry.name,
                        })),
                      ],
                    }}
                    value={presetId}
                    disabled={busy}
                    onChange={(next) => setPresetId(String(next))}
                  />
                </div>
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => {
                    const provider = {
                      ...createLlmProvider(preset),
                      id: requestId(),
                    };
                    updateView({ connections: [...providers, provider] });
                    setConnectionId(provider.id);
                  }}
                >
                  <Plus className="size-4" />
                  添加服务
                </Button>
              </div>
              {preset ? (
                <div className="space-y-2 text-sm text-muted-foreground">
                  <p className="break-all font-mono text-xs">
                    {preset.baseUrl}
                  </p>
                  <p>{preset.note}</p>
                  <a
                    href={preset.docsUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-primary underline underline-offset-4"
                  >
                    {preset.name}官方接入文档
                  </a>
                </div>
              ) : null}
              <p className="text-xs leading-6 text-muted-foreground">
                预设会填入名称、API 地址和已有的模型示例，添加后均可修改。
                模型权限和价格以平台控制台为准，密钥需自行填写。添加不会保存或发送请求。
              </p>
            </CardContent>
          </Card>
          {paused.map((connection) => (
            <Card key={String(pauses[String(connection.id)])}>
              <CardContent
                className="flex flex-wrap items-center justify-between gap-3"
                role="status"
              >
                <p className="min-w-0 flex-1 basis-64">
                  {text(connection.name)}{" "}
                  因余额不足或需要付费已暂停。充值后可继续执行仍有预算的任务，可能产生费用。
                  恢复不会延长原任务的截止时间。若摘要已超时，请在转写页选择“补做失败摘要”，或在场次页选择“生成整场总结”。
                </p>
                <Button disabled={busy} onClick={() => void resume(connection)}>
                  恢复任务
                </Button>
              </CardContent>
            </Card>
          ))}
          {providers.map((provider, index) => (
            <Card key={String(provider.id)}>
              <CardContent>
                <div className="mb-5 flex justify-between">
                  <h2 className="font-medium">
                    {text(provider.name, `服务 ${index + 1}`)}
                    {provider.api_key_set ? (
                      <Badge variant="outline" className="ml-3">
                        密钥已配置
                      </Badge>
                    ) : null}
                  </h2>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={
                      busy ||
                      routes.some(
                        (route) => route.connection_id === provider.id,
                      )
                    }
                    title="先移除引用此连接的路由，再移除连接"
                    onClick={() =>
                      updateView({
                        connections: providers.filter((_, i) => i !== index),
                      })
                    }
                  >
                    <Trash2 className="size-4" />
                    移除
                  </Button>
                </div>
                <fieldset disabled={busy} className="grid gap-4 md:grid-cols-2">
                  {connectionFields.map((field) => (
                    <FormField
                      key={field.name}
                      field={field}
                      value={provider[field.name]}
                      onChange={(next) => update(index, next, field.name)}
                    />
                  ))}
                </fieldset>
              </CardContent>
            </Card>
          ))}
          {!draft.dirty &&
            rows(view.probe_diagnostics).map((diagnostic) => (
              <Card key={text(diagnostic.route_id)}>
                <CardContent className="space-y-2">
                  <strong>
                    {text(diagnostic.route_id)} · 已保存的探测诊断
                  </strong>
                  <p className="text-sm">{text(diagnostic.detail)}</p>
                  <ModelProbeSummary diagnostic={diagnostic} />
                </CardContent>
              </Card>
            ))}
          {!providers.length && (
            <Empty
              title="还没有配置大模型服务"
              description="添加支持兼容接口的服务，启用摘要、高光分析与文案生成。"
            />
          )}
          <Card>
            <CardContent className="space-y-4">
              <h2 className="font-medium">添加业务路由</h2>
              <div className="grid gap-4 md:grid-cols-2">
                <FormField
                  field={{
                    name: "new_capability",
                    label: "业务能力",
                    options: capabilityOptions,
                  }}
                  value={capability}
                  disabled={busy}
                  onChange={(value) => setCapability(String(value))}
                />
                <FormField
                  field={{
                    name: "new_connection",
                    label: "使用连接",
                    options: providers.map((item) => ({
                      value: String(item.id),
                      label: text(item.name),
                    })),
                  }}
                  value={connectionId}
                  disabled={busy}
                  onChange={(value) => setConnectionId(String(value))}
                />
              </div>
              <Button
                variant="outline"
                disabled={
                  busy || !providers.some((item) => item.id === connectionId)
                }
                onClick={() => {
                  const connection = providers.find(
                    (item) => item.id === connectionId,
                  );
                  updateView({
                    routes: [
                      ...routes,
                      {
                        id: requestId(),
                        name:
                          capabilityOptions.find(
                            (item) => item.value === capability,
                          )?.label || "新路由",
                        capability,
                        connection_id: connectionId,
                        model:
                          capability === "asr" ? "" : connection?.model || "",
                        enabled: true,
                        priority: 100,
                        web_search_param: "",
                        deepseek_search_enabled: false,
                        supports_image_input: false,
                        price_cached_input_per_m: null,
                        context_window_tokens: null,
                        max_input_tokens: null,
                        max_output_tokens: null,
                        price_input_per_m: 0,
                        price_output_per_m: 0,
                      },
                    ],
                  });
                }}
              >
                <Plus className="size-4" />
                添加路由
              </Button>
              <p className="text-xs text-muted-foreground">
                同一业务可添加多个路由，按较小优先级先调用。远程语音转写只使用转写设置中明确选中的一条路由；本地
                CUDA 转写保持原有设置。
              </p>
            </CardContent>
          </Card>
          {routes.map((route, index) => (
            <Card key={String(route.id)}>
              <CardContent className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="font-medium">
                    {text(route.name)} ·{" "}
                    {
                      capabilityOptions.find(
                        (item) => item.value === route.capability,
                      )?.label
                    }
                  </h2>
                  <div className="flex gap-2">
                    {route.capability !== "asr" && (
                      <Button
                        variant="outline"
                        disabled={busy || !route.enabled}
                        onClick={() => void save(String(route.id))}
                      >
                        <FlaskConical className="size-4" />
                        测试此路由
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      disabled={busy || view.asr_selection === route.id}
                      onClick={() =>
                        updateView({
                          routes: routes.filter((_, item) => item !== index),
                        })
                      }
                    >
                      <Trash2 className="size-4" />
                      移除路由
                    </Button>
                  </div>
                </div>
                {view.asr_selection === route.id && (
                  <p className="text-xs text-muted-foreground">
                    当前已被远程转写选中。需要先在转写设置中更换选择，才能停用或移除此路由。
                  </p>
                )}
                <fieldset disabled={busy} className="grid gap-4 md:grid-cols-2">
                  {[
                    {
                      name: "connection_id",
                      label: "服务连接",
                      required: true,
                      options: providers.map((item) => ({
                        value: String(item.id),
                        label: text(item.name),
                      })),
                    },
                    ...routeFields,
                  ]
                    .filter(
                      (field) =>
                        route.capability !== "asr" ||
                        ![
                          "web_search_param",
                          "deepseek_search_enabled",
                          "supports_image_input",
                          "context_window_tokens",
                          "max_input_tokens",
                          "max_output_tokens",
                          "price_input_per_m",
                          "price_cached_input_per_m",
                          "price_output_per_m",
                        ].includes(field.name),
                    )
                    .map((field) => (
                      <FormField
                        key={field.name}
                        field={field}
                        value={route[field.name]}
                        onChange={(value) => {
                          const reset =
                            field.name === "capability" && value === "asr"
                              ? {
                                  web_search_param: "",
                                  deepseek_search_enabled: false,
                                  supports_image_input: false,
                                  context_window_tokens: null,
                                  max_input_tokens: null,
                                  max_output_tokens: null,
                                  price_input_per_m: 0,
                                  price_cached_input_per_m: null,
                                  price_output_per_m: 0,
                                }
                              : {};
                          updateView({
                            routes: routes.map((item, position) =>
                              position === index
                                ? { ...item, ...reset, [field.name]: value }
                                : item,
                            ),
                          });
                        }}
                      />
                    ))}
                </fieldset>
                {route.capability !== "asr" && (
                  <ModelCapacitySummary
                    route={route}
                    connection={providers.find(
                      (item) => item.id === route.connection_id,
                    )}
                    capacities={rows(view.model_capacities)}
                  />
                )}
              </CardContent>
            </Card>
          ))}
          {draft.dirty && (
            <Button
              variant="ghost"
              onClick={() => draft.reset()}
              disabled={busy}
            >
              放弃全部修改
            </Button>
          )}
        </div>
      </QueryState>
      {error && (
        <p role="alert" className="error-panel">
          {error}；草稿已保留。
        </p>
      )}
      {results.length > 0 && (
        <Card>
          <CardContent className="space-y-4">
            {results.map((result, index) => (
              <div key={index} className="flex flex-wrap gap-3 text-sm">
                <Status value={result.ok ? "success" : "failed"} />
                <strong>{text(result.name || result.id)}</strong>
                <span className="text-muted-foreground">
                  {text(result.detail)}
                </span>
                {result.diagnostic != null && (
                  <div className="w-full space-y-1">
                    <p>
                      {result.persisted
                        ? "诊断已保存"
                        : "临时诊断；草稿或测试期间已变化的配置不会保存诊断"}
                    </p>
                    <ModelProbeSummary diagnostic={obj(result.diagnostic)} />
                  </div>
                )}
              </div>
            ))}
          </CardContent>
        </Card>
      )}
    </Frame>
  );
}

export default LlmPage;
