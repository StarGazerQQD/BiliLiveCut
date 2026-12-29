import { useEffect, useState, useRef } from "react";
import { api, send, type Schemas } from "@/api/client";
import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/workbench";

type State = Schemas["LabState"];
type NumericInput = number | "";
type Arm = {
  route: string;
  weights: Record<string, NumericInput>;
  threshold: NumericInput;
};
function readNumber(input: HTMLInputElement): NumericInput {
  return Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : "";
}

function inputError(iou: NumericInput, arms: Arm[]): string {
  if (iou === "" || iou <= 0 || iou > 1) return "IoU 下限须大于 0 且不超过 1。";
  for (const [i, arm] of arms.entries()) {
    if (arm.route) continue;
    const group = i === 0 ? "A 组" : "B 组";
    if (arm.threshold === "" || arm.threshold < 0 || arm.threshold > 1)
      return group + "入选下限须在 0 到 1 之间。";
    let sum = 0;
    for (const weight of Object.values(arm.weights)) {
      if (weight === "" || weight < 0)
        return group + "请填写所有权重，权重不能为负数。";
      sum += weight;
    }
    if (!Number.isFinite(sum) || sum <= 0)
      return group + "权重之和须为大于 0 的有限数。";
  }
  return "";
}
const labels: Record<string, string> = {
  volume: "音量",
  danmaku: "弹幕",
  keywords: "关键词",
  speech_rate: "语速",
  laughter: "笑声",
  trend: "热度",
  danmaku_sentiment: "弹幕情绪",
  audio_events: "音频事件",
};
const pct = (v: number | null) =>
  v == null ? "未知" : (v * 100).toFixed(1) + "%";

type Retry = { route: string; retry: Schemas["LabRetry"] };

function Results({
  report,
  routes,
  retry,
}: {
  report: Schemas["LabReport"];
  routes: (Schemas["LabRoute"] | undefined)[];
  retry: (action: Retry) => Promise<void>;
}) {
  const groups = [report.left, report.right];
  return (
    <div aria-live="polite">
      <p>
        共同可评测 {report.common} 条，正例 {report.positives}，负例{" "}
        {report.negatives}。仅代表已标注候选。
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        {groups.map((group, i) => (
          <section className="rounded-md border p-3" key={i}>
            <h4>
              {i === 0 ? "A" : "B"} 组 · 缺少判断 {group.missing} 条
            </h4>
            <p>
              缺少输入 {group.unavailable}，未评测 {group.unevaluated}
              ，请求中或结果未确认 {group.unconfirmed}，失败 {group.failed}
            </p>
            <p>
              IoU 召回率 {pct(group.recall)}（匹配 {group.matches}）
            </p>
            <p>
              误报率 {pct(group.false_positive_rate)}（误报{" "}
              {group.false_positives}）
            </p>
            {(["tokens", "usd"] as const).map((field) => {
              const values = group.curve.map((p) => p[field]);
              const peak = groups.reduce(
                (m, g) =>
                  g.curve.reduce((a, p) => Math.max(a, p[field] ?? 0), m),
                0,
              );
              const last = values.at(-1);
              const label =
                field === "tokens" ? "累计 Token" : "累计估算费用（美元）";
              const points = values
                .map((v, j) =>
                  v === null
                    ? ""
                    : ((j + 1) * 298) /
                        Math.max(1, ...groups.map((g) => g.curve.length)) +
                      "," +
                      (54 - (50 * v) / (peak || 1)),
                )
                .join(" ");
              return (
                <figure key={field}>
                  <figcaption>
                    {label}{" "}
                    {last == null
                      ? "未知"
                      : field === "usd"
                        ? last.toFixed(6)
                        : last}
                  </figcaption>
                  <svg
                    role="img"
                    aria-label={label + "随评测样本数的变化"}
                    viewBox="0 0 300 60"
                    className="w-full bg-muted/50"
                  >
                    <polyline
                      points={"0,54 " + points}
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2"
                    />
                  </svg>
                </figure>
              );
            })}
            {Object.entries(group.errors).map(([key, error]) => {
              const route = routes[i];
              const receipt = group.retryable?.[key];
              const shared = routes[0]?.id === routes[1]?.id;
              return (
                <div key={key}>
                  <p>
                    {key} · {error}
                  </p>
                  {route && receipt && (!shared || i === 0) && (
                    <ConfirmButton
                      title="仅重试这条评测？"
                      description={
                        (shared ? "A、B" : i === 0 ? "A" : "B") +
                        " 组 · " +
                        route.name +
                        " · " +
                        key +
                        "。原请求可能已计费。重新发送本条证据可能再次产生费用，其他样本不会重发。"
                      }
                      onConfirm={() =>
                        retry({
                          route: route.id,
                          retry: {
                            sample_key: key,
                            receipt,
                            confirm_possible_charge: true,
                          },
                        })
                      }
                    >
                      重试此条
                    </ConfirmButton>
                  )}
                </div>
              );
            })}
          </section>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">
        曲线按样本时间累计，含失败和重试请求。缺失用量时曲线停止，未知费用不计作零。
      </p>
    </div>
  );
}

export function EvaluationLab({ sid }: { sid: number }) {
  const path = "/api/sessions/" + sid + "/evaluation-lab";
  const [state, setState] = useState<State>();
  const [version, setVersion] = useState("");
  const [arms, setArms] = useState<Arm[]>([]);
  const [iou, setIou] = useState<NumericInput>(0.5);
  const [report, setReport] = useState<Schemas["LabReport"]>();
  const [running, setRunning] = useState<"batch" | "single" | null>(null);
  const busy = running !== null;
  const [message, setMessage] = useState("");
  const stop = useRef(false);
  useEffect(
    () => () => {
      stop.current = true;
    },
    [],
  );
  const dataset = state?.versions.find((v) => v.id === version);
  const invalid = inputError(iou, arms);
  async function run(action: "load" | "freeze" | "compare" | "model" | Retry) {
    if (busy) return;
    if (invalid && action !== "load" && action !== "freeze") return;
    setRunning(action === "model" ? "batch" : "single");
    setReport(undefined);
    setMessage("");
    stop.current = false;
    try {
      if (action === "load" || action === "freeze") {
        const next =
          action === "load"
            ? await api<State>(path)
            : await send<State>(path, "POST");
        setState(next);
        setVersion(next.versions[0]?.id ?? "");
        setArms(
          ["A", "B"].map(() => ({
            route: "",
            weights: next.weights,
            threshold: 0.5,
          })),
        );
        return;
      }
      if (typeof action === "object") {
        setMessage("正在重试 " + action.retry.sample_key);
        const step = await send<Schemas["StepResult"]>(path + "/step", "POST", {
          version,
          confirm: true,
          ...action,
        });
        setMessage(
          step.error ? "本条重试失败 · " + step.error : "本条评测已完成",
        );
      } else if (action === "model" && dataset) {
        let failure: string | null = null;
        for (const route of new Set(arms.map((a) => a.route).filter(Boolean))) {
          let remaining = dataset.replayable;
          while (remaining > 0 && !stop.current) {
            setMessage(
              (state?.routes.find((r) => r.id === route)?.name ?? "") +
                " · 最多剩余 " +
                remaining +
                " 条",
            );
            const step = await send<Schemas["StepResult"]>(
              path + "/step",
              "POST",
              { version, route, confirm: true },
            );
            if (step.error) {
              failure = step.error;
              break;
            }
            if (step.remaining >= remaining)
              throw new Error("进度未更新，请刷新核对");
            remaining = step.remaining;
          }
          if (failure || stop.current) break;
        }
        setMessage(
          failure
            ? "已停止后续调用 · " + failure
            : stop.current
              ? "已停止后续调用"
              : "本轮结束，已领取的样本未重发",
        );
      }
      const [left, right] = arms.map((a) =>
        a.route
          ? { route: a.route }
          : { rules: { weights: a.weights }, threshold: a.threshold },
      );
      setReport(
        await send<Schemas["LabReport"]>(path + "/compare", "POST", {
          version,
          left,
          right,
          iou,
        }),
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "评测失败");
    } finally {
      setRunning(null);
    }
  }
  const models = new Set(arms.map((a) => a.route).filter(Boolean)).size;
  return (
    <details
      className="rounded-lg border p-4"
      onToggle={(e) => {
        if (e.currentTarget.open && !state && !busy) void run("load");
      }}
    >
      <summary className="cursor-pointer font-medium">
        编辑质量评测实验室
      </summary>
      <p className="my-2 text-sm">
        冻结本场人工批准和明确驳回的样本。比较结果不改动审核决定或正式配置。
      </p>
      <Button disabled={busy} onClick={() => void run("load")}>
        刷新基准集
      </Button>
      <Button disabled={busy || !state} onClick={() => void run("freeze")}>
        冻结人工审核样本
      </Button>
      {state && dataset && (
        <>
          <fieldset
            disabled={busy}
            className="my-3 space-y-3"
            onChange={() => {
              setReport(undefined);
              setMessage("");
            }}
          >
            <label>
              基准集{" "}
              <select
                value={version}
                onChange={(e) => setVersion(e.target.value)}
              >
                {state.versions.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.id.slice(0, 10)} · 正例 {v.positive} · 负例 {v.negative}{" "}
                    · 排除 {v.excluded}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {" "}
              IoU 下限{" "}
              <input
                className="w-20"
                type="number"
                step="any"
                min="0"
                max="1"
                value={iou}
                onChange={(e) => setIou(readNumber(e.target))}
              />
            </label>
            <div className="grid gap-3 md:grid-cols-2">
              {arms.map((arm, i) => {
                const update = (change: Partial<Arm>) =>
                  setArms(
                    arms.map((a, j) => (j === i ? { ...a, ...change } : a)),
                  );
                return (
                  <div className="space-y-2 rounded-md border p-3" key={i}>
                    <label>
                      {i === 0 ? "A" : "B"} 组{" "}
                      <select
                        className="max-w-full"
                        value={arm.route}
                        onChange={(e) => update({ route: e.target.value })}
                      >
                        <option value="">八维规则评分</option>
                        {state.routes.map((r) => (
                          <option key={r.id} value={r.id}>
                            {r.name}
                          </option>
                        ))}
                      </select>
                    </label>
                    {!arm.route && (
                      <div className="grid gap-2 sm:grid-cols-2">
                        {Object.entries(arm.weights).map(([key, value]) => (
                          <label key={key}>
                            {labels[key] ?? key}{" "}
                            <input
                              className="w-20"
                              type="number"
                              step="any"
                              min="0"
                              value={value}
                              onChange={(e) =>
                                update({
                                  weights: {
                                    ...arm.weights,
                                    [key]: readNumber(e.target),
                                  },
                                })
                              }
                            />
                          </label>
                        ))}
                        <label>
                          入选下限{" "}
                          <input
                            className="w-20"
                            type="number"
                            step="any"
                            min="0"
                            max="1"
                            value={arm.threshold}
                            onChange={(e) =>
                              update({ threshold: readNumber(e.target) })
                            }
                          />
                        </label>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
            {invalid && <p role="alert">{invalid}</p>}
            <Button disabled={!!invalid} onClick={() => void run("compare")}>
              比较已有结果
            </Button>
            {models > 0 && (
              <ConfirmButton
                disabled={busy || !!invalid || !dataset.replayable}
                title="确认调用所选模型？"
                description={
                  "最多 " +
                  models * dataset.replayable +
                  " 条评测，按当前预算和云端证据设置发送素材，含重试可能产生费用。已领取的样本不会重发。"
                }
                onConfirm={async () => {
                  void run("model");
                }}
              >
                运行所选模型
              </ConfirmButton>
            )}
          </fieldset>
          {running === "batch" && (
            <Button
              onClick={() => {
                stop.current = true;
              }}
            >
              当前样本后停止
            </Button>
          )}
        </>
      )}
      {message && <p role="status">{message}</p>}
      {report && (
        <Results
          report={report}
          routes={arms.map((arm) =>
            state?.routes.find((r) => r.id === arm.route),
          )}
          retry={run}
        />
      )}
    </details>
  );
}
