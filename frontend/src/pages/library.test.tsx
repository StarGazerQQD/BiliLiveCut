import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import {
  DanmakuPage,
  RecordingPage,
  SchedulesPage,
  TranscriptsPage,
} from "./library";
import { SourceReplayPanel } from "@/components/source-replay";

vi.mock("@/api/auth", () => ({
  authHeaders: () => ({}),
  useAuth: () => ({ ready: true, authenticated: true }),
  expireAuth: vi.fn(),
  refreshAuth: vi.fn(),
}));
afterEach(() => vi.unstubAllGlobals());

it.each([true, false])(
  "toggles an enabled=%s schedule using the query parameter",
  async (enabled) => {
    const fetcher = vi.fn(async (path: string, _init?: RequestInit) =>
      Response.json(
        path === "/api/schedules"
          ? [
              {
                id: 7,
                room_id: 4,
                room_title: "直播间标题",
                uploader_name: "主播",
                enabled,
              },
            ]
          : {},
      ),
    );
    vi.stubGlobal("fetch", fetcher);
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SchedulesPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole("heading", { name: "直播间标题" }),
    ).toBeVisible();
    await userEvent.click(
      await screen.findByRole("button", { name: enabled ? "停用" : "启用" }),
    );
    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        `/api/schedules/7?enabled=${!enabled}`,
        expect.objectContaining({ method: "PATCH" }),
      ),
    );
    expect(
      fetcher.mock.calls.find(([, init]) => init?.method === "PATCH")?.[1]
        ?.body,
    ).toBeUndefined();
    view.unmount();
    client.clear();
  },
);

it("requests only the selected segment and time after opening its evidence", async () => {
  const fetcher = vi.fn(async (path: string) => {
    const url = new URL(path, "http://localhost");
    return Response.json({
      mode: url.searchParams.get("mode"),
      revisions: [],
      sources: [],
      selected: null,
      frozen: null,
      compression: null,
      evidence_roots: [],
      consumed_roots: [],
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <SourceReplayPanel session={17} segment={2} />
    </QueryClientProvider>,
  );
  expect(fetcher).not.toHaveBeenCalled();
  await userEvent.click(screen.getByText("来源与版本"));
  expect(await screen.findByText("该时点没有可核对的转写。")).toBeVisible();
  const first = new URL(fetcher.mock.calls[0][0], "http://localhost");
  expect(first.pathname).toBe("/api/sessions/17/segments/2/evidence");
  expect(first.searchParams.get("mode")).toBe("current");
  await userEvent.selectOptions(screen.getByLabelText("查看方式"), "as_of");
  expect(fetcher).toHaveBeenCalledTimes(1);
  fireEvent.change(screen.getByLabelText("回放时点（本地时间）"), {
    target: { value: "2026-11-04T10:15" },
  });
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  const second = new URL(fetcher.mock.calls[1][0], "http://localhost");
  expect(second.searchParams.get("mode")).toBe("as_of");
  expect(second.searchParams.get("at")).toBe(
    new Date("2026-11-04T10:15").toISOString(),
  );
  await userEvent.selectOptions(screen.getByLabelText("查看方式"), "corrected");
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
  view.unmount();
  client.clear();
});

it("stops the database room and never substitutes the public room number", async () => {
  const fetcher = vi.fn(async (path: string) =>
    Response.json(
      path === "/api/recording"
        ? [
            { id: 1, room_id: 9001, room_db_id: 7, status: "recording" },
            { id: 2, room_id: 9002, room_db_id: null, status: "starting" },
          ]
        : {},
    ),
  );
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <RecordingPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const buttons = await screen.findAllByRole("button", { name: "停止录制" });
  expect(buttons[1]).toBeDisabled();
  await userEvent.click(buttons[0]);
  await userEvent.click(await screen.findByText("确认操作"));
  await waitFor(() =>
    expect(
      fetcher.mock.calls
        .map(([url]) => url)
        .filter((url) => url.endsWith("/stop")),
    ).toEqual(["/api/rooms/7/stop"]),
  );
  view.unmount();
  client.clear();
});

it("opens the original segment of a paid message and shows its receipt-based estimate", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        sessions: [],
        recent: [
          {
            id: 9,
            type: "superchat",
            content: "谢谢",
            source_location: {
              session_id: 7,
              status: "located",
              time_basis: "estimated_from_receipt",
              collected_at: "2026-10-25T08:00:00Z",
              spans: [
                {
                  status: "located",
                  segment_id: 2,
                  source_start_s: 1,
                  source_end_s: 1,
                  media_url: "/api/sessions/7/segments/2/source",
                },
              ],
            },
          },
        ],
      }),
    ),
  );
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/?session=7"]}>
        <DanmakuPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "原片定位" }),
  );
  expect(screen.getByText(/按接收时间估算/)).toBeVisible();
  expect(screen.getByLabelText("定位到原片")).toHaveAttribute(
    "src",
    "/api/sessions/7/segments/2/source",
  );
  view.unmount();
  client.clear();
});

it("shows the searched manual text, its timing precision and earlier text versions", async () => {
  const manual = "安静的答谢";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      const url = new URL(path, "http://localhost");
      expect(url.searchParams.get("q")).toBe("安静");
      return Response.json([
        {
          id: 1,
          session_id: 7,
          scope: "full_segment",
          timing_precision: "segment",
          alignment_label: "声音与文字无法可靠匹配",
          text: manual,
          manual_text: manual,
          refined_text: "旧整理结果",
          raw_text: "识别原文",
          source_location: null,
          corrections: [
            {
              corrected_at: "2026-10-25T08:00:00Z",
              actor: "审核员甲",
              original_text: "先前正文",
              corrected_text: manual,
            },
          ],
        },
      ]);
    }),
  );
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/?session=7&q=安静"]}>
        <TranscriptsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("完整分段转写 · 段级定位")).toBeVisible();
  expect(screen.getByText("音字对齐 · 声音与文字无法可靠匹配")).toBeVisible();
  expect(screen.getByText(manual, { selector: "p" })).toBeVisible();
  await userEvent.click(screen.getByText("转写来源与校正记录"));
  expect(screen.getByText("旧整理结果")).toBeVisible();
  expect(screen.getByText("识别原文")).toBeVisible();
  expect(screen.getByText(/修改前：先前正文/)).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "原片定位" }));
  expect(screen.getByText("时间或分段未知")).toBeVisible();
  expect(screen.queryByLabelText("定位到原片")).toBeNull();
  view.unmount();
  client.clear();
});

it("renders the API summary and its pending-context state beside unchanged ASR", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify([
            {
              id: 7,
              session_id: 1,
              segment_seq: 0,
              text: "原始转写内容。",
              summary: "连续上下文摘要内容。",
              summary_status: "ready",
              summary_needs_context: true,
            },
          ]),
          { headers: { "Content-Type": "application/json" } },
        ),
    ),
  );
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/?session=1"]}>
        <TranscriptsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("连续上下文摘要内容。")).toBeInTheDocument();
  expect(screen.getByText("原始转写内容。")).toBeInTheDocument();
  expect(screen.getByText(/后文到达后补充理解/)).toBeInTheDocument();
  view.unmount();
  client.clear();
});

it("confirms a whole-session retry once and reloads the preserved and waiting states", async () => {
  const user = userEvent.setup();
  const submitted: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        submitted.push(String(url));
        return Response.json({ requested: true });
      }
      const waiting = submitted.length > 0;
      const summary_progress = {
        status: waiting ? "waiting_retry" : "partial_failed",
        ready: 19,
        failed: waiting ? 0 : 1,
        preserved: waiting ? 0 : 1,
        retrying: waiting ? 1 : 0,
        pending: 0,
      };
      return Response.json([
        {
          id: 7,
          session_id: 1,
          text: "正文一",
          summary_progress,
          summary_status: waiting ? "pending" : "ready",
          summary_retry_at: waiting ? "2026-12-26T00:10:00Z" : null,
          summary_error: "provider_error",
          context_summary: "保留的原摘要",
        },
        {
          id: 8,
          session_id: 1,
          text: "正文二",
          summary_progress,
          summary_status: "ready",
        },
      ]);
    }),
  );
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/?session=1"]}>
        <TranscriptsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(
    await screen.findByText("场次 #1 分段摘要 · 部分失败"),
  ).toBeInTheDocument();
  expect(screen.getByText(/成功 19 · 失败 1/)).toBeInTheDocument();
  expect(screen.getByText(/本次生成失败，沿用上次/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "补做失败摘要" }));
  expect(screen.getByText(/可能产生费用/)).toBeInTheDocument();
  expect(submitted).toEqual([]);
  await user.click(screen.getByRole("button", { name: "确认操作" }));
  expect(
    await screen.findByText("场次 #1 分段摘要 · 等待重试"),
  ).toBeInTheDocument();
  expect(screen.getByText(/分段摘要等待重试 ·/)).toBeInTheDocument();
  expect(screen.getByText("保留的原摘要")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "补做失败摘要" })).toBeNull();
  expect(submitted).toEqual([
    expect.stringMatching(/\/api\/sessions\/1\/retry-failed-summaries$/),
  ]);
  view.unmount();
  client.clear();
});

it.each([
  ["pending", "分段摘要等待前文或处理"],
  ["running", "分段摘要生成中"],
  ["stale", "原文已变化，分段摘要待更新"],
  ["failed", "分段摘要生成失败 · invalid_output"],
])(
  "keeps the refinement summary visible while context is %s",
  async (status, label) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json([
          {
            id: 7,
            session_id: 1,
            text: "转写正文。",
            refinement_summary: "第一段整理摘要。",
            summary: null,
            context_summary: null,
            summary_status: status,
            summary_error: status === "failed" ? "invalid_output" : null,
          },
          {
            id: 8,
            session_id: 1,
            text: "下一段正文。",
            refinement_summary: "第二段整理摘要。",
            summary: "第二段连续上下文。",
            context_summary: "第二段连续上下文。",
            summary_status: "ready",
          },
        ]),
      ),
    );
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/?session=1"]}>
          <TranscriptsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("第一段整理摘要。")).toBeInTheDocument();
    expect(screen.getByText("第二段整理摘要。")).toBeInTheDocument();
    expect(screen.getByText("第二段连续上下文。")).toBeInTheDocument();
    expect(screen.getAllByText("本段转写摘要")).toHaveLength(2);
    expect(screen.getByText("连续上下文摘要")).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
    view.unmount();
    client.clear();
  },
);

it("pages old sessions and returns to the same page without loading all history", async () => {
  const requests: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      const url = new URL(path, "http://localhost");
      requests.push(url);
      expect(url.pathname).toBe("/api/danmaku");
      const scoped = url.searchParams.get("session_id");
      const offset = Number(url.searchParams.get("session_offset"));
      const id = scoped || (offset === 0 ? "30" : "1");
      return new Response(
        JSON.stringify({
          available: true,
          total: 100,
          recent: [{ content: `弹幕${id}`, ts: "2026-10-25T00:00:00Z" }],
          sessions: [
            {
              session_id: id,
              count: 0,
              intensity: 0,
              evidence: { state: "failed" },
              source_label: "来源",
              session_title: "场次标题",
            },
          ],
          session_pagination: {
            offset,
            limit: 12,
            total: 13,
            has_more: offset === 0,
          },
        }),
        { headers: { "Content-Type": "application/json" } },
      );
    }),
  );
  const user = userEvent.setup();
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DanmakuPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("弹幕30")).toBeInTheDocument();
  expect(screen.getByText("失败")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "下一页" }));
  expect(await screen.findByText("弹幕1")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "查看本场弹幕" }));
  await waitFor(() =>
    expect(
      requests.some((url) => url.searchParams.get("session_id") === "1"),
    ).toBe(true),
  );
  await user.click(screen.getByRole("button", { name: "← 返回全部场次" }));
  expect(screen.getByText("第 2 页")).toBeInTheDocument();
  expect(screen.getByText("弹幕1")).toBeInTheDocument();
  expect(
    requests.every(
      (url) =>
        url.searchParams.get("session_limit") === "12" &&
        url.searchParams.get("limit") === "200",
    ),
  ).toBe(true);
  view.unmount();
  client.clear();
});
