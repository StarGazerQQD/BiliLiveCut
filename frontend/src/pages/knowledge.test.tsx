import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router";
import KnowledgePage from "./knowledge";

vi.mock("@/api/auth", () => ({
  authHeaders: () => ({}),
  useAuth: () => ({ ready: true, authenticated: true }),
  expireAuth: vi.fn(),
  refreshAuth: vi.fn(),
}));
afterEach(() => vi.unstubAllGlobals());

it("keeps the user's correction on conflict and submits the reviewed revision", async () => {
  const version = {
    entry: "a".repeat(32),
    sequence: 1,
    action: "create",
    decision: "pending",
    origin: "manual",
    actor: "admin",
    scope: { kind: "global", key: "global" },
    statement: {
      topic: "赛制",
      body: "原解释",
      category: "knowledge",
      form: "definition",
    },
    evidence: [],
    recorded_at: "2026-01-01T00:00:00Z",
  };
  const writes: { expected: number; correction: { body: string } }[] = [];
  const fetcher = vi.fn(async (input: string, init?: RequestInit) => {
    const url = new URL(input, "http://localhost");
    if (url.pathname.endsWith("accumulation"))
      return Response.json({ enabled: false });
    if (url.pathname.endsWith(version.entry) && init?.method === "PATCH") {
      const data = JSON.parse(String(init.body));
      writes.push(data);
      if (writes.length === 1) {
        version.sequence = 2;
        version.statement.body = "来自另一位编辑的解释";
        return Response.json({ detail: "记录已更新" }, { status: 409 });
      }
      version.sequence = 3;
      version.statement.body = data.correction.body;
      return Response.json(version);
    }
    if (url.pathname.endsWith(version.entry))
      return Response.json({
        history: [version],
        conflicts: [],
        first_occurrence: null,
        sources: [],
      });
    return Response.json({ total: 1, items: [version] });
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <KnowledgePage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /赛制.*原解释/ }));
  await user.click(await screen.findByRole("button", { name: "纠正内容" }));
  const field = screen.getByLabelText("修订内容");
  await user.clear(field);
  await user.type(field, "已核实的解释");
  await user.click(screen.getByRole("button", { name: "保存纠正" }));
  await screen.findByRole("button", { name: "使用最新版本" });
  expect(field).toHaveValue("已核实的解释");
  expect(screen.getByRole("button", { name: "保存纠正" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "使用最新版本" }));
  await user.click(screen.getByRole("button", { name: "保存纠正" }));
  await waitFor(() => expect(writes.map((w) => w.expected)).toEqual([1, 2]));
  expect(writes[1].correction.body).toBe("已核实的解释");
  await user.selectOptions(screen.getByLabelText("检索范围"), "room");
  await user.type(screen.getByLabelText("参考场次编号"), "17");
  await user.type(screen.getByLabelText("搜索知识"), "赛制");
  await user.click(screen.getByRole("button", { name: "查询" }));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          new URL(url, "http://localhost").searchParams.get("session_id") ===
          "17",
      ),
    ).toBe(true),
  );
  expect(
    within(view.container).getByRole("checkbox", { name: /自动积累/ }),
  ).not.toBeChecked();
  view.unmount();
  client.clear();
});
