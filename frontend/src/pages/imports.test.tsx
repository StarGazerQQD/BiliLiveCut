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
