import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import ImportsPage from "./imports";

vi.mock("@/api/auth", () => ({
  authHeaders: () => ({}),
  useAuth: () => ({ ready: true, authenticated: true }),
  expireAuth: vi.fn(),
  refreshAuth: vi.fn(),
}));
afterEach(() => vi.unstubAllGlobals());

it("previews ordered parts and per-part archives as one session only on request", async () => {
  const requests: unknown[] = [];
  vi.stubGlobal("fetch", async (_path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      requests.push(JSON.parse(String(init.body)));
      return Response.json({ detail: "导入请求编号已使用" }, { status: 409 });
    }
    return Response.json({ imports: [], local_links: true });
  });
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ImportsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const input = await screen.findByLabelText("选择录播视频");
  await userEvent.upload(input, [
    new File(["x"], "10.mp4"),
    new File(["y"], "2.mp4"),
  ]);
  await userEvent.upload(
    screen.getByLabelText("选择弹幕文件"),
    new File(["x"], "2.jsonl"),
  );
  const merge = screen.getByLabelText(/按文件名自然排序，合并/);
  expect(merge).not.toBeChecked();
  await userEvent.click(merge);
  const preview = screen.getByLabelText("文件配对与上传队列");
  expect(preview).toHaveTextContent("共 2 段 · 合为 1 场");
  expect(preview.querySelector("li")).toHaveTextContent("2.mp4 → 2.jsonl");
  expect(screen.getByLabelText(/本机硬链接/)).not.toBeChecked();
  expect(screen.getByText(/原片目录或存储根目录的 import-inbox/)).toBeVisible();
  await userEvent.upload(input, [
    new File(["x"], "2_2.mp4"),
    new File(["y"], "2.mp4"),
  ]);
  expect(preview.querySelector("li")).toHaveTextContent("2.mp4 → 2.jsonl");
  await userEvent.click(screen.getByText("上传并开始分析"));
  await waitFor(() =>
    expect(requests).toEqual([
      expect.objectContaining({
        video_name: "2.mp4",
        comments_name: "2.jsonl",
        extra_parts: [{ video_name: "2_2.mp4", comments_name: null }],
      }),
    ]),
  );
  view.unmount();
  client.clear();
});

it.each(["failed", "cancelled"])(
  "retries the existing %s job for a sealed recording",
  async (status) => {
    const fetcher = vi.fn(async (path: string, _init?: RequestInit) =>
      Response.json(
        path === "/api/recording-imports"
          ? {
              imports: [
                { id: "video", sealed: true, job: { id: "job1", status } },
              ],
            }
          : { id: "job1", status: "queued" },
      ),
    );
    vi.stubGlobal("fetch", fetcher);
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ImportsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "重新处理" }),
    );
    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        "/api/jobs/job1/retry",
        expect.objectContaining({ method: "POST" }),
      ),
    );
    expect(fetcher.mock.calls.map(([path]) => path)).not.toContain(
      "/api/recording-imports/video/start",
    );
    view.unmount();
    client.clear();
  },
);
