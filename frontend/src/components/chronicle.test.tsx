import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { NarrativeEditor } from "./narrative-editor";

afterEach(() => vi.unstubAllGlobals());

function ClipLocation() {
  const { pathname, search } = useLocation();
  return <output>{pathname + search}</output>;
}

it("按主播分页搜索并沿命中场次登记手选区间，保存后才允许出片", async () => {
  const user = userEvent.setup();
  const path = "/api/sessions/5/narrative";
  const requests: string[] = [];
  let draft = { revision: 0, ranges: [] };
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    requests.push(url);
    if (url === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        username: "editor",
        role: "admin",
      });
    if (url === "/api/history/sessions")
      return Response.json(
        [5, 9].map((session_id) => ({
          session_id,
          creator: "123",
          platform: "bilibili",
          name: "测试",
        })),
      );
    if (url.endsWith("/chapters"))
      return Response.json({ edition: { chapters: [] }, locations: [] });
    if (url.startsWith("/api/history/search?")) {
      const page = url.endsWith("offset=30");
      return Response.json({
        total: 31,
        items: [
          {
            hit: {
              session_id: 9,
              record: { event: { id: "1", text: page ? "再战" : "初战" } },
            },
            location: {
              status: "located",
              session_id: 9,
              session_start_s: 1,
              session_end_s: 3,
              spans: [{ segment_id: 77 }],
            },
          },
        ],
      });
    }
    if (url === path) {
      if (init?.method === "PUT")
        draft = { ...JSON.parse(String(init.body)), revision: 1 };
      return Response.json({ draft, pieces: [], cues: [], frames: 0 });
    }
    if (url === path + "/render?revision=1" && init?.method === "POST")
      return Response.json({ status: "accepted", job: { id: "a" } });
    if (url === "/api/jobs/a")
      return Response.json({ status: "succeeded", result: { clip_id: 32 } });
    throw new Error("意外请求");
  });
  await refreshAuth();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/sessions/5"]}>
        <Routes>
          <Route path="/sessions/:id" element={<NarrativeEditor sid={5} />} />
          <Route path="/clips" element={<ClipLocation />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await user.click(screen.getByText("多段剪辑草稿"));
  await user.click(await screen.findByLabelText("检索本主播全部场次"));
  await user.type(screen.getByLabelText("查找互动或字幕"), "战");
  await user.click(screen.getByText("查找原片"));
  await user.click(await screen.findByText("下一页"));
  await user.click(await screen.findByText(/场次 #9 · 再战/));
  await user.click(screen.getByText("加入草稿"));
  expect(screen.getByText("渲染编年史")).toBeDisabled();
  await user.click(screen.getByText("保存多段草稿"));
  await waitFor(() => expect(screen.getByText("渲染编年史")).toBeEnabled());
  expect(
    requests.some(
      (url) =>
        url.includes("platform=bilibili&creator=123") &&
        url.endsWith("offset=30"),
    ),
  ).toBe(true);
  expect(draft.ranges).toMatchObject([
    { session_id: 9, owner: 77, start_us: 1000000, end_us: 3000000 },
  ]);
  await user.click(screen.getByText("渲染编年史"));
  await user.click(await screen.findByText("确认操作"));
  const link = await screen.findByRole("link", { name: /成片 #32/ });
  expect(link).toHaveAttribute("href", "/clips?status=reviewing");
  await user.click(link);
  expect(
    await screen.findByText("/clips?status=reviewing"),
  ).toBeInTheDocument();
  expect(requests.some((url) => url.endsWith("/publish"))).toBe(false);
});
