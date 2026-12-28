import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { clearDrafts } from "@/lib/drafts";
import { LlmPage, PerformancePage } from "./admin";

vi.mock("@/api/auth", () => ({
  authHeaders: () => ({}),
  useAuth: () => ({ ready: true, authenticated: true }),
  expireAuth: vi.fn(),
  refreshAuth: vi.fn(),
}));
afterEach(() => {
  vi.unstubAllGlobals();
  clearDrafts();
});

it("resumes only the displayed pause and keeps unsaved edits", async () => {
  let paused = true;
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/model-configuration/resume" && init?.method === "POST") {
      expect(JSON.parse(String(init.body))).toEqual({
        connection_id: "one",
        pause_id: "request1",
      });
      paused = false;
    }
    return Response.json({
      connections: [{ id: "one", name: "连接一" }],
      balance_pauses: paused ? { one: "request1" } : {},
      routes: [],
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <LlmPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const input = await screen.findByDisplayValue("连接一");
  expect(screen.getByText(/恢复不会延长原任务的截止时间/)).toHaveTextContent(
    /补做失败摘要.*生成整场总结/,
  );
  await userEvent.type(input, "草稿");
  await userEvent.click(screen.getByRole("button", { name: "恢复任务" }));
  await waitFor(() => expect(screen.queryByText("恢复任务")).toBeNull());
  expect(screen.getByDisplayValue("连接一草稿")).toBeInTheDocument();
  view.unmount();
  client.clear();
});

it("creates a service and associated route without requiring randomUUID", async () => {
  vi.stubGlobal("crypto", {
    getRandomValues: crypto.getRandomValues.bind(crypto),
  });
  const fetcher = vi.fn(async (_path: string, _init?: RequestInit) =>
    Response.json({ connections: [], routes: [] }),
  );
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <LlmPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "添加服务" }),
  );
  await userEvent.click(screen.getByRole("button", { name: "添加路由" }));
  await userEvent.click(screen.getByRole("button", { name: "保存连接与路由" }));
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      "/api/model-configuration",
      expect.objectContaining({ method: "PUT" }),
    ),
  );
  const saved = fetcher.mock.calls.find(
    ([, init]) => init?.method === "PUT",
  )?.[1];
  const { connections, routes } = JSON.parse(String(saved?.body));
  expect(connections[0].id).toMatch(/^[a-f0-9]{32}$/);
  expect(routes[0].id).toMatch(/^[a-f0-9]{32}$/);
  expect(routes[0].id).not.toBe(connections[0].id);
  expect(routes[0].connection_id).toBe(connections[0].id);
  view.unmount();
  client.clear();
});

it.each(["none", "refreshed", "stale", "failed-refresh", "keep", "retry-read"])(
  "keeps performance revision and edits across refresh, conflict=%s",
  async (mode) => {
    const conflict = mode !== "none";
    let revision = 1;
    let failRefresh = mode === "failed-refresh" || mode === "retry-read";
    const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/settings/performance") {
        return Response.json({
          configured_profile: "balanced",
          effective_profile: "eco",
          recording_active: true,
          recording_backoff_active: true,
          host_cpu_count: 16,
          cpu_threads: 4,
          ffmpeg_threads: 2,
          hw_encode_concurrency: 1,
          hw_encode_in_use: 0,
          asr_batch_size: 1,
          gpu_duty_cycle_pct: 45,
          process_priority: "idle",
          prefer_single_pass_variants: false,
          idle_model_unload_cap_s: 30,
          native_max_threads: 4,
        });
      }
      if (path === "/api/settings/configuration" && init?.method === "PATCH") {
        if (conflict && revision === 1) {
          revision = 2;
          return Response.json({ detail: "配置已变更" }, { status: 409 });
        }
        revision += 1;
        return Response.json({ ok: true, revision });
      }
      if (revision === 2 && failRefresh) {
        failRefresh = false;
        return Response.json({ detail: "配置暂不可读" }, { status: 403 });
      }
      return Response.json({
        revision,
        fields: [
          {
            key: "performance_profile",
            value: "balanced",
            default: "balanced",
          },
          {
            key: "performance_auto_eco_on_recording",
            value: true,
            default: true,
          },
          {
            key: "performance_process_priority",
            value: "auto",
            default: "auto",
          },
          { key: "performance_max_cpu_threads", value: 0, default: 0 },
          {
            key: "performance_ffmpeg_threads",
            value: conflict && revision > 1 ? 6 : 0,
            default: 0,
          },
          { key: "performance_hw_encode_concurrency", value: 0, default: 0 },
          { key: "performance_asr_batch_size", value: 0, default: 0 },
          { key: "performance_gpu_duty_cycle_pct", value: 0, default: 0 },
        ],
      });
    });
    vi.stubGlobal("fetch", fetcher);
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <PerformancePage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText(/检测到活动直播录制正在进行/),
    ).toBeInTheDocument();
    expect(screen.getByText("4 / 16")).toBeInTheDocument();
    expect(screen.getByLabelText(/硬件编码器并发上限/)).toHaveAttribute(
      "max",
      "8",
    );
    expect(screen.getByLabelText(/本地 ASR 推理批大小/)).toHaveAttribute(
      "max",
      "32",
    );
    expect(screen.getByText(/默认硬件编码 1 路.*85%/)).toBeInTheDocument();

    await userEvent.click(
      await screen.findByRole("button", { name: /自定义细调（Custom）/ }),
    );
    const dutyInput = screen.getByLabelText(/本地推理 GPU 占空比百分比/);
    await userEvent.clear(dutyInput);
    await userEvent.type(dutyInput, "5");
    await userEvent.click(screen.getByRole("button", { name: "保存性能设置" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "GPU 占空比必须为 0（自动）或 10–100 之间的整数",
    );

    await userEvent.clear(dutyInput);
    await userEvent.type(dutyInput, "75");
    if (mode === "refreshed") {
      act(() => {
        client.setQueryData(["api", "/api/settings/configuration"], {
          revision: 2,
          fields: [{ key: "performance_ffmpeg_threads", value: 6 }],
        });
      });
      expect(await screen.findByText(/其他页面已更新配置/)).toBeInTheDocument();
    }
    await userEvent.click(screen.getByRole("button", { name: "保存性能设置" }));

    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        "/api/settings/configuration",
        expect.objectContaining({ method: "PATCH" }),
      ),
    );
    const patchInit = fetcher.mock.calls.find(
      ([path, init]) =>
        path === "/api/settings/configuration" && init?.method === "PATCH",
    )?.[1];
    const payload = JSON.parse(String(patchInit?.body));
    expect(payload.revision).toBe(1);
    expect(Object.keys(payload.values).sort()).toEqual([
      "performance_gpu_duty_cycle_pct",
      "performance_profile",
    ]);
    expect(payload.values.performance_profile).toBe("custom");
    expect(payload.values.performance_gpu_duty_cycle_pct).toBe(75);
    if (conflict) {
      expect(
        await screen.findByText(/未保存的修改草稿已保留/),
      ).toBeInTheDocument();
      expect(dutyInput).toHaveValue(75);
      if (mode === "keep" || mode === "retry-read") {
        if (mode === "retry-read") {
          expect(await screen.findByText(/配置读取失败/)).toBeInTheDocument();
          expect(
            screen.getByRole("button", { name: "保存性能设置" }),
          ).toBeDisabled();
          await userEvent.click(screen.getByRole("button", { name: "刷新" }));
        }
        await userEvent.click(
          await screen.findByRole("button", {
            name: "采用最新版本号并保留当前草稿",
          }),
        );
        expect(screen.getByLabelText(/单任务 FFmpeg/)).toHaveValue(6);
        expect(dutyInput).toHaveValue(75);
        expect(
          fetcher.mock.calls.filter(([, init]) => init?.method === "PATCH"),
        ).toHaveLength(1);
        await userEvent.click(
          screen.getByRole("button", { name: "保存性能设置" }),
        );
        const patches = fetcher.mock.calls.filter(
          ([, init]) => init?.method === "PATCH",
        );
        expect(patches).toHaveLength(2);
        expect(JSON.parse(String(patches[1][1]?.body))).toEqual({
          revision: 2,
          values: {
            performance_profile: "custom",
            performance_gpu_duty_cycle_pct: 75,
          },
          clear: [],
          reset: [],
        });
        view.unmount();
        client.clear();
        return;
      }
      if (mode === "failed-refresh") {
        expect(await screen.findByText(/配置读取失败/)).toBeInTheDocument();
        expect(
          screen.getByRole("button", { name: "保存性能设置" }),
        ).toBeDisabled();
        await userEvent.click(screen.getByRole("button", { name: "刷新" }));
      }
      expect(await screen.findByText(/其他页面已更新配置/)).toBeInTheDocument();
      expect(dutyInput).toHaveValue(75);
      await userEvent.click(
        screen.getByRole("button", { name: "放弃未保存修改" }),
      );
      expect(screen.getByLabelText(/单任务 FFmpeg/)).toHaveValue(6);
      await userEvent.click(
        screen.getByRole("button", { name: /自定义细调（Custom）/ }),
      );
      await userEvent.click(
        screen.getByRole("button", { name: "保存性能设置" }),
      );
      const patches = fetcher.mock.calls.filter(
        ([, init]) => init?.method === "PATCH",
      );
      expect(patches).toHaveLength(2);
      expect(JSON.parse(String(patches[1][1]?.body))).toEqual({
        revision: 2,
        values: { performance_profile: "custom" },
        clear: [],
        reset: [],
      });
      await waitFor(() =>
        expect(
          screen.queryByRole("button", { name: "放弃未保存修改" }),
        ).not.toBeInTheDocument(),
      );
    }

    view.unmount();
    client.clear();
  },
);
