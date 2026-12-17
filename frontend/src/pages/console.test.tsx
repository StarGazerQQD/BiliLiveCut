import type { ReactElement } from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { clearDrafts } from "@/lib/drafts";
import NotificationsPage from "./notifications";
import { PluginSettingsPage } from "./admin/plugins-page";
import { TemplatesPage } from "./admin/templates-page";
import { ReviewPage } from "./review";
import KnowledgePage from "./knowledge";
import { MonitorPage } from "./operations";

afterEach(() => {
  vi.unstubAllGlobals();
  clearDrafts();
});

async function openPage(
  page: ReactElement,
  respond: (path: string, init?: RequestInit) => Response,
  role = "admin",
) {
  const fetcher = vi.fn(async (path: string, init?: RequestInit) =>
    path === "/auth/status"
      ? Response.json({
          enabled: true,
          username: role,
          role,
          authenticated: true,
        })
      : respond(path, init),
  );
  vi.stubGlobal("fetch", fetcher);
  await refreshAuth();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/review/24"]}>
        <Routes>
          <Route path="/review/:id" element={page} />
          <Route path="/review" element={<p>已返回审核队列</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetcher;
}

it("reloads conflicting notification settings without losing edits or silently clearing credentials", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  const writes: unknown[] = [];
  let revision = 3;
  let failRefresh = true;
  await openPage(<NotificationsPage />, (path, init) => {
    if (path.endsWith("/email")) return Response.json({ verified: false });
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      if (revision === 3) {
        revision++;
        return Response.json({ detail: "版本冲突" }, { status: 409 });
      }
    } else if (revision === 4 && failRefresh) {
      failRefresh = false;
      return Response.json({ detail: "未读取" }, { status: 409 });
    }
    return Response.json({
      revision,
      fields: [
        { key: "smtp_host", value: "old" },
        { key: "smtp_password", secret: true, configured: true },
        { key: "lark_app_secret", secret: true, configured: true },
      ],
    });
  });
  await userEvent.click(
    await screen.findByRole("button", { name: /清空密钥.*SMTP/ }),
  );
  await userEvent.click(
    screen.getByRole("button", { name: /清空密钥.*App Secret/ }),
  );
  await userEvent.click(
    screen.getByRole("button", { name: /点击撤销.*App Secret/ }),
  );
  await userEvent.type(screen.getByLabelText("SMTP 服务器"), ".new");
  const save = screen.getByRole("button", { name: "保存设置" });
  await userEvent.click(save);
  const refresh = await screen.findByRole("button", {
    name: "读取最新配置并保留草稿",
  });
  expect(save).toBeDisabled();
  await userEvent.click(refresh);
  await screen.findByText(/未能读取新版本/);
  expect(save).toBeDisabled();
  await userEvent.click(refresh);
  await waitFor(() => expect(save).toBeEnabled());
  expect(screen.getByLabelText("SMTP 服务器")).toHaveValue("old.new");
  expect(writes).toHaveLength(1);
  await userEvent.click(save);
  await waitFor(() =>
    expect(writes).toEqual(
      [3, 4].map((revision) => ({
        revision,
        values: { smtp_host: "old.new" },
        clear: ["smtp_password"],
      })),
    ),
  );
});

it("clears only optional configured plugin secrets with explicit null", async () => {
  const writes: unknown[] = [];
  await openPage(<PluginSettingsPage />, (_, init) => {
    if (init?.method === "PATCH") writes.push(JSON.parse(String(init.body)));
    return Response.json({
      fields: [
        { key: "fixed", kind: "password", configured: true, required: true },
        { key: "other", kind: "password", configured: true, required: false },
      ],
    });
  });
  await userEvent.click(
    await screen.findByRole("button", { name: "编辑设置" }),
  );
  expect(screen.getAllByRole("button", { name: /清空密钥/ })).toHaveLength(1);
  await userEvent.click(
    screen.getByRole("button", { name: /清空密钥.*other/ }),
  );
  await userEvent.click(screen.getByRole("button", { name: "保存修改" }));
  expect(writes).toEqual([{ values: { fixed: "", other: null } }]);
});

it("sends ASS enums as allowed integers", async () => {
  const writes: unknown[] = [];
  const template = {
    id: 2,
    name: "字幕",
    bold: 0,
    italic: 0,
    underline: 0,
    strikeout: 0,
    alignment: 2,
    border_style: 1,
  };
  await openPage(<TemplatesPage />, (path, init) => {
    if (init?.method === "PUT") writes.push(JSON.parse(String(init.body)));
    return Response.json(path.endsWith("/2") ? template : [template]);
  });
  await userEvent.click(await screen.findByText("查看与编辑"));
  await userEvent.click(await screen.findByText("编辑全部参数"));
  const dialog = within(screen.getByRole("dialog"));
  expect(dialog.getAllByRole("combobox")).toHaveLength(6);
  await userEvent.selectOptions(dialog.getByLabelText("粗体"), "-1");
  await userEvent.selectOptions(dialog.getByLabelText("字幕对齐"), "9");
  await userEvent.selectOptions(dialog.getByLabelText("边框样式"), "3");
  await userEvent.click(dialog.getByText("保存修改"));
  expect(writes).toEqual([
    expect.objectContaining({ bold: -1, alignment: 9, border_style: 3 }),
  ]);
});

it("can rebuild the knowledge index only after confirmation", async () => {
  const requests = await openPage(<KnowledgePage />, (path) =>
    Response.json(
      path.endsWith("rebuild-index")
        ? { revisions: 8 }
        : path.endsWith("accumulation")
          ? { enabled: false }
          : { items: [], total: 0 },
    ),
  );
  await userEvent.click(screen.getByRole("button", { name: "重建全文索引" }));
  expect(
    requests.mock.calls.some(([path]) => path.endsWith("rebuild-index")),
  ).toBe(false);
  await userEvent.click(screen.getByText("确认重建"));
  await screen.findByText("本次重建已索引 8 条修订");
  expect(requests).toHaveBeenCalledWith(
    "/api/knowledge/rebuild-index",
    expect.objectContaining({ method: "POST" }),
  );
});

it.each(["reviewer", "admin"])(
  "protects candidate deletion for %s",
  async (role) => {
    const deletes: string[] = [];
    await openPage(
      <ReviewPage />,
      (path, init) => {
        if (init?.method === "DELETE") {
          deletes.push(path);
          if (deletes.length === 1)
            return Response.json({ detail: "候选仍关联成品" }, { status: 409 });
          return Response.json({ status: "deleted" });
        }
        if (path.includes("/waveform")) return Response.json({ peaks: [] });
        return Response.json({
          candidate: { id: 24 },
          viewer: { role, blinded: true },
          workflow: { claim: { active: false } },
        });
      },
      role,
    );
    await screen.findByLabelText("调整秒数");
    if (role === "reviewer") {
      expect(screen.queryByText("删除候选")).not.toBeInTheDocument();
      return;
    }
    await userEvent.click(screen.getByRole("button", { name: "删除候选" }));
    expect(deletes).toHaveLength(0);
    await userEvent.click(screen.getByText("确认删除"));
    await screen.findByText("候选仍关联成品");
    await userEvent.click(screen.getByText("确认删除"));
    await screen.findByText("已返回审核队列");
    expect(deletes).toEqual(["/api/candidates/24", "/api/candidates/24"]);
  },
);

it("distinguishes missing samples from a measured zero and caps history at 60", async () => {
  const current = {
    recording_hours: 3,
    avg_times: { asr_ms: 0, render_ms: 10 },
    db_lock_wait_avg_ms: 0,
    sample_counts: { asr_ms: 0, render_ms: 2, db_lock_wait_avg_ms: 1 },
  };
  await openPage(<MonitorPage />, (path) =>
    Response.json(
      path === "/api/metrics"
        ? {
            current,
            history: Array.from({ length: 65 }, (_, i) => ({
              ...current,
              timestamp: 1750000000 + i,
            })),
          }
        : path === "/api/monitor"
          ? {
              accelerators: { matching: "Rust" },
              hf_endpoint_configured: false,
            }
          : {},
    ),
  );
  await screen.findByText("0 ms（1 次）", { selector: "dd" });
  expect(screen.getByText("暂无样本", { selector: "dd" })).toBeInTheDocument();
  expect(screen.getByText("Rust")).toBeInTheDocument();
  await userEvent.click(screen.getByText("最近 60 次定时采样"));
  expect(screen.getAllByRole("row")).toHaveLength(61);
});
