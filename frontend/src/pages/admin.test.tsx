import { render, screen, waitFor } from "@testing-library/react";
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

it("renders hardware governor telemetry, validates GPU duty cycle, and saves profile settings", async () => {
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
      return Response.json({ ok: true, revision: "rev-2" });
    }
    return Response.json({
      revision: "rev-1",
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
        { key: "performance_ffmpeg_threads", value: 0, default: 0 },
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
  expect(payload.revision).toBe("rev-1");
  expect(payload.values.performance_profile).toBe("custom");
  expect(payload.values.performance_gpu_duty_cycle_pct).toBe(75);

  view.unmount();
  client.clear();
});
