import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { ReviewPage, ReviewQueuePage } from "./review";
import { Evidence } from "./review/shared";

it("审片转写只在存在声纹区间时显示匿名分段标记", () => {
  const { rerender } = render(
    <Evidence
      value={{
        text: "片内台词",
        speaker_turns: [
          { speaker: "host", label: "主播", segment_id: 2, start: 1, end: 2.5 },
        ],
      }}
    />,
  );
  expect(screen.getByText("分段 2 · 主播 1.0–2.5 秒")).toBeTruthy();
  rerender(<Evidence value={{ text: "历史文字" }} />);
  expect(screen.queryByLabelText("说话人时间轴")).toBeNull();
  expect(screen.getByText("历史文字")).toBeTruthy();
});

afterEach(() => vi.unstubAllGlobals());

it("分流试听跳过输入框，列表更新关闭旧确认框，快速驳回携带本次证据版本", async () => {
  let revision = "a";
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        username: "admin",
        role: "admin",
      });
    if (init?.method === "POST")
      return Response.json({ success: [], failed: [] });
    return Response.json({
      items: [1, 2].map((id) => ({
        id,
        session_id: 1,
        eligible: true,
        advice: "needs_review",
        bucket: "low",
        confidence: 0.2,
        triage_revision: revision + id,
      })),
      total: 2,
    });
  });
  vi.stubGlobal("fetch", fetcher);
  await refreshAuth();
  const cache = new QueryClient();
  const pause = vi
    .spyOn(HTMLMediaElement.prototype, "pause")
    .mockImplementation(() => {});
  const load = vi
    .spyOn(HTMLMediaElement.prototype, "load")
    .mockImplementation(() => {});
  const view = render(
    <QueryClientProvider client={cache}>
      <MemoryRouter initialEntries={["/review?triage=low"]}>
        <ReviewQueuePage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  try {
    const start = await screen.findByText("驳回本页低置信候选");
    await userEvent.keyboard("j");
    expect(screen.getByLabelText("峰值试听").getAttribute("src")).toContain(
      "/1/preview?peak=true",
    );
    await userEvent.keyboard("j");
    expect(pause).toHaveBeenCalled();
    expect(screen.getByLabelText("峰值试听").getAttribute("src")).toContain(
      "/2/preview?",
    );
    await userEvent.click(screen.getByLabelText("选择候选 1"));
    await userEvent.type(screen.getByLabelText("编辑目标"), "k");
    expect(screen.getByLabelText("峰值试听").getAttribute("src")).toContain(
      "/2/preview?",
    );
    await userEvent.click(start);
    expect(await screen.findByText("确认操作")).toBeInTheDocument();
    revision = "b";
    await cache.invalidateQueries();
    await waitFor(() => expect(screen.queryByText("确认操作")).toBeNull());
    await userEvent.click(screen.getByText("驳回本页低置信候选"));
    await userEvent.click(await screen.findByText("确认操作"));
    await waitFor(() =>
      expect(
        fetcher.mock.calls.find(([path]) => path === "/api/candidates/batch"),
      ).toBeTruthy(),
    );
    const sent = fetcher.mock.calls.find(
      ([path]) => path === "/api/candidates/batch",
    );
    expect(JSON.parse(String(sent?.[1]?.body))).toEqual({
      action: "reject_low",
      candidate_ids: [1, 2],
      triage_revisions: { 1: "b1", 2: "b2" },
      goal: "k",
    });
  } finally {
    view.unmount();
    cache.clear();
    pause.mockRestore();
    load.mockRestore();
  }
});

async function editor(flash = false, role = "reviewer") {
  const start = "2026-01-01T00:00:10+00:00";
  const end = "2026-01-01T00:00:30+00:00";
  let adjusted = start;
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        username: "alice",
        role,
      });
    if (path.endsWith("/adjust")) {
      const delta = JSON.parse(String(init?.body)).adjust_s;
      adjusted = new Date(Date.parse(start) + delta * 1000).toISOString();
    }
    if (path.endsWith("/undo")) adjusted = start;
    if (path.includes("/waveform"))
      return Response.json({ peaks: [0.1], duration_s: 20 });
    return Response.json({
      candidate: {
        id: 22,
        start_ts: start,
        end_ts: end,
        session_id: 7,
        flash_revision: "a".repeat(64),
      },
      viewer: { actor: "alice", blinded: true, role },
      workflow: {
        claim: { active: true, claimed_by: "alice" },
        can_undo: true,
      },
      boundary: { adjusted_start_ts: adjusted, adjusted_end_ts: end },
      preview_url: "/review/api/22/preview",
      media_url: "/api/clips/42/video",
    });
  });
  vi.stubGlobal("fetch", fetcher);
  await refreshAuth();
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[flash ? "/review/22?flash=1" : "/review/22"]}
      >
        <Routes>
          <Route path="/review/:id" element={<ReviewPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByLabelText("调整秒数");
  const video = () => view.container.querySelector("video");
  return {
    video,
    fetcher,
    close: () => {
      view.unmount();
      client.clear();
    },
  };
}

it.each(["admin", "reviewer"])(
  "打开快报只预览，管理员确认后才投稿 %s",
  async (role) => {
    const { fetcher, close } = await editor(true, role);
    try {
      expect(screen.getByLabelText("峰值预览").getAttribute("src")).toContain(
        "/22/preview?peak=true",
      );
      const submissions = () =>
        fetcher.mock.calls.filter(([path]) => path.endsWith("/flash"));
      expect(submissions()).toHaveLength(0);
      if (role === "reviewer") {
        expect(screen.queryByRole("button", { name: "闪切投稿" })).toBeNull();
        return;
      }
      await userEvent.click(screen.getByRole("button", { name: "闪切投稿" }));
      expect(submissions()).toHaveLength(0);
      await userEvent.click(
        await screen.findByRole("button", { name: "确认闪切投稿" }),
      );
      await screen.findByText(/闪切投稿已受理/);
      expect(submissions()).toHaveLength(1);
      expect(JSON.parse(String(submissions()[0][1]?.body))).toEqual({
        revision: "a".repeat(64),
      });
    } finally {
      close();
    }
  },
);

it("keeps a signed offset draft and only submits a valid numeric offset", async () => {
  const { fetcher, close } = await editor();
  const input = screen.getByLabelText("调整秒数");
  const move = screen.getByRole("button", { name: "移动 3 秒" });
  await userEvent.clear(input);
  expect(move).toBeDisabled();
  await userEvent.type(input, "-901");
  expect(input).toHaveValue(-901);
  expect(move).toBeDisabled();
  await userEvent.clear(input);
  await userEvent.type(input, "-5.2");
  expect(input).toHaveValue(-5.2);
  await userEvent.click(move);
  await waitFor(() =>
    expect(
      fetcher.mock.calls.find(([path]) => path.endsWith("/adjust")),
    ).toBeDefined(),
  );
  const request = fetcher.mock.calls.find(([path]) => path.endsWith("/adjust"));
  expect(JSON.parse(String(request?.[1]?.body)).adjust_s).toBe(-5.2);
  close();
});

it("reloads the preview and waveform for the same bounds and restores the clip on undo", async () => {
  const { video, fetcher, close } = await editor();
  const original = video();
  expect(original).toHaveAttribute("src", "/api/clips/42/video");
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([path]) => path.includes("/waveform?") && path.includes("clip_id=42"),
      ),
    ).toBe(true),
  );
  await userEvent.click(screen.getByRole("button", { name: "移动 3 秒" }));
  await waitFor(() =>
    expect(video()?.getAttribute("src")).toMatch(
      /^\/review\/api\/22\/preview\?start=/,
    ),
  );
  expect(video()).not.toBe(original);
  const suffix = video()?.getAttribute("src")?.split("?")[1];
  await waitFor(() =>
    expect(fetcher.mock.calls.map(([path]) => path)).toContain(
      "/review/api/22/waveform?" + suffix,
    ),
  );
  await userEvent.click(screen.getByRole("button", { name: "撤销最近操作" }));
  await waitFor(() =>
    expect(video()).toHaveAttribute("src", "/api/clips/42/video"),
  );
  close();
});
