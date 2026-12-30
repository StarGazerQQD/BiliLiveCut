import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { EvaluationLab } from "./evaluation-lab";

afterEach(() => vi.unstubAllGlobals());

it("compares frozen labels without sending a model request and clears stale metrics", async () => {
  const user = userEvent.setup();
  const left = {
    missing: 0,
    unavailable: 0,
    unevaluated: 0,
    unconfirmed: 0,
    failed: 0,
    errors: {},
    matches: 1,
    recall: 1,
    false_positive_rate: null,
    false_positives: 0,
    curve: [{ tokens: 0, usd: 0 }],
  };
  const fetch = vi.fn(async (url: string) =>
    Response.json(
      url.endsWith("/compare")
        ? {
            common: 1,
            positives: 1,
            negatives: 0,
            left,
            right: {
              ...left,
              missing: 10,
              unavailable: 1,
              unevaluated: 2,
              unconfirmed: 3,
              failed: 4,
              curve: [{ tokens: 42, usd: null }],
            },
          }
        : {
            versions: [
              {
                id: "a".repeat(64),
                positive: 11,
                negative: 0,
                replayable: 10,
                excluded: 2,
              },
            ],
            weights: { volume: 1 },
            routes: [{ id: "b".repeat(64), name: "分析模型" }],
          },
    ),
  );
  vi.stubGlobal("fetch", fetch);
  render(<EvaluationLab sid={4} />);
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByText("编辑质量评测实验室"));
  await user.selectOptions(await screen.findByLabelText(/B 组/), "分析模型");
  await user.click(screen.getByText("比较已有结果"));
  expect(await screen.findByText(/累计 Token 42/)).toBeInTheDocument();
  expect(screen.getByText(/B 组 · 缺少判断 10 条/)).toBeInTheDocument();
  expect(
    screen.getByText(/缺少输入 1，未评测 2，请求中或结果未确认 3，失败 4/),
  ).toBeInTheDocument();
  expect(screen.getByText(/累计估算费用.*未知/)).toBeInTheDocument();
  expect(screen.getAllByRole("img")).toHaveLength(4);
  await user.click(screen.getByText("运行所选模型"));
  expect(await screen.findByText(/可能产生费用/)).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(2);
  await user.keyboard("{Escape}");
  await user.selectOptions(screen.getByLabelText(/B 组/), "八维规则评分");
  expect(screen.queryByText(/累计 Token 42/)).not.toBeInTheDocument();
});

it("blocks invalid inputs before any paid step and ignores hidden rule weights", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async () =>
    Response.json({
      versions: [{ id: "a".repeat(64), replayable: 1 }],
      weights: { volume: 1 },
      routes: [{ id: "b".repeat(64), name: "分析模型" }],
    }),
  );
  vi.stubGlobal("fetch", fetch);
  render(<EvaluationLab sid={4} />);
  await user.click(screen.getByText("编辑质量评测实验室"));
  await user.selectOptions(await screen.findByLabelText(/B 组/), "分析模型");
  const compare = screen.getByRole("button", { name: "比较已有结果" });
  const run = screen.getByRole("button", { name: "运行所选模型" });
  const iou = screen.getByLabelText(/IoU 下限/);
  expect(iou).toBeValid();
  for (const [field, bad, good] of [
    [iou, "0", "0.45"],
    [screen.getByLabelText(/入选下限/), "1.1", "0"],
    [screen.getByLabelText(/音量/), "0", "0.35"],
  ] as const) {
    await user.clear(field);
    expect(field).toHaveValue(null);
    expect(compare).toBeDisabled();
    expect(run).toBeDisabled();
    await user.type(field, bad);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(compare).toBeDisabled();
    expect(run).toBeDisabled();
    await user.clear(field);
    await user.type(field, good);
    expect(compare).toBeEnabled();
    expect(run).toBeEnabled();
  }
  await user.clear(screen.getByLabelText(/音量/));
  await user.selectOptions(screen.getByLabelText(/A 组/), "分析模型");
  expect(run).toBeEnabled();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("stops on failure and retries only the confirmed sample once for a shared route", async () => {
  const user = userEvent.setup();
  const version = "a".repeat(64);
  const route = "b".repeat(64);
  const receipt = "c".repeat(64);
  const key = "hotspot:6";
  const steps: unknown[] = [];
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/step")) {
      steps.push(JSON.parse(String(init?.body)));
      return Response.json({
        remaining: 4,
        error: steps.length === 1 ? "unavailable" : null,
      });
    }
    if (url.endsWith("/compare")) {
      const failed = steps.length === 1;
      const group = {
        missing: failed ? 5 : 4,
        unavailable: 0,
        unevaluated: 4,
        unconfirmed: 0,
        failed: failed ? 1 : 0,
        errors: failed ? { [key]: "unavailable" } : {},
        retryable: failed ? { [key]: receipt } : {},
        matches: 0,
        recall: null,
        false_positive_rate: null,
        false_positives: 0,
        curve: [{ tokens: null, usd: null }],
      };
      return Response.json({
        common: failed ? 0 : 1,
        positives: 0,
        negatives: failed ? 0 : 1,
        left: group,
        right: group,
      });
    }
    return Response.json({
      versions: [{ id: version, replayable: 5 }],
      weights: { volume: 1 },
      routes: [{ id: route, name: "分析模型" }],
    });
  });
  vi.stubGlobal("fetch", fetch);
  render(<EvaluationLab sid={4} />);
  await user.click(screen.getByText("编辑质量评测实验室"));
  await user.selectOptions(await screen.findByLabelText(/A 组/), "分析模型");
  await user.selectOptions(screen.getByLabelText(/B 组/), "分析模型");
  await user.click(screen.getByText("运行所选模型"));
  await user.click(await screen.findByText("确认操作"));
  expect(await screen.findByText(/已停止后续调用/)).toBeInTheDocument();
  await user.click(await screen.findByText("重试此条"));
  expect(
    screen.getByText(/分析模型.*hotspot:6.*原请求可能已计费/),
  ).toBeInTheDocument();
  await user.keyboard("{Escape}");
  expect(steps).toEqual([{ version, route, confirm: true }]);
  await user.click(screen.getByText("重试此条"));
  await user.click(await screen.findByText("确认操作"));
  expect(await screen.findByText(/共同可评测 1 条/)).toBeInTheDocument();
  expect(steps).toEqual([
    { version, route, confirm: true },
    {
      version,
      route,
      confirm: true,
      retry: { sample_key: key, receipt, confirm_possible_charge: true },
    },
  ]);
  expect(screen.queryByText("重试此条")).not.toBeInTheDocument();
});
