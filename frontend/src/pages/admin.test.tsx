import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { clearDrafts } from "@/lib/drafts";
import { LlmPage } from "./admin";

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
