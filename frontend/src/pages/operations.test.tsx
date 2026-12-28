import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { UploadsPage } from "./operations";

const auth = vi.hoisted(() => ({
  ready: true,
  authenticated: true,
  role: "admin",
}));
vi.mock("@/api/auth", () => ({
  authHeaders: () => ({}),
  useAuth: () => auth,
  expireAuth: vi.fn(),
  refreshAuth: vi.fn(),
}));
afterEach(() => vi.unstubAllGlobals());

it("confirms only the reviewed scheduled platform and generation", async () => {
  auth.role = "admin";
  const task = {
    id: 9,
    clip_id: 8,
    uploader: "youtube_shorts",
    publish_generation: 2,
    status: "reconciliation_required",
    scheduled_at: "2030-01-01T00:00:00Z",
  };
  const fetcher = vi.fn(async (_path: string, init?: RequestInit) =>
    init?.method === "POST"
      ? Response.json({ status: "published" })
      : Response.json([task]),
  );
  vi.stubGlobal("fetch", fetcher);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <UploadsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(await screen.findByText("确认平台已收稿"));
  expect(fetcher.mock.calls.some(([, init]) => init?.method === "POST")).toBe(
    false,
  );
  await userEvent.type(screen.getByRole("textbox", { name: /稿件号/ }), "r+1");
  await userEvent.click(screen.getByText("已核实收稿"));
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      "/api/clips/8/confirm-manual-upload?platform=youtube_shorts&submission_id=r%2B1&upload_task_id=9&publish_generation=2",
      expect.objectContaining({ method: "POST" }),
    ),
  );
});

it.each(["admin", "reviewer"])(
  "limits negative confirmation to admins (%s)",
  async (role) => {
    auth.role = role;
    const task = {
      id: 7,
      clip_id: 8,
      uploader: "biliup",
      publish_generation: 3,
      status: "reconciliation_required",
    };
    const fetcher = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        task.status = "failed_permanent";
        return Response.json({ status: task.status });
      }
      return Response.json([task]);
    });
    vi.stubGlobal("fetch", fetcher);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <UploadsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("投稿任务 #7");
    expect(screen.queryByText("重试上传")).toBeNull();
    if (role === "reviewer") {
      expect(screen.queryByText("确认平台未收稿")).toBeNull();
      return;
    }
    await userEvent.click(screen.getByText("确认平台未收稿"));
    expect(
      fetcher.mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toHaveLength(0);
    await userEvent.click(screen.getByText("已核实未收稿"));
    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        "/api/uploads/7/confirm-not-received",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            clip_id: 8,
            publish_generation: 3,
            confirmed: true,
          }),
        }),
      ),
    );
    await screen.findByText("重试上传");
    expect(
      fetcher.mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toHaveLength(1);
  },
);
