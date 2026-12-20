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
