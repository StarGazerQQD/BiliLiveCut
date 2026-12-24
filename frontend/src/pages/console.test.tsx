import type { ReactElement } from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { clearDrafts, hasDrafts } from "@/lib/drafts";
import { PasswordButton } from "@/components/shell";
import { FormDialog } from "@/components/workbench";
import NotificationsPage from "./notifications";
import ConfigurationPage from "./configuration";
import { PluginSettingsPage } from "./admin/plugins-page";
import { TemplatesPage } from "./admin/templates-page";
import { ReviewPage } from "./review";
import { CollectionPage } from "./topics";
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

it("never adds either admin password to global drafts and clears them on close", async () => {
  await openPage(<PasswordButton />, () => Response.json({}));
  const trigger = screen.getByRole("button", { name: "修改后台密码" });
  await userEvent.click(trigger);
  await userEvent.type(screen.getByLabelText(/当前密码/), "oldValue");
  await userEvent.type(screen.getByLabelText(/新密码/), "replacementValue");
  expect(hasDrafts()).toBe(false);
  await userEvent.keyboard("{Escape}");
  await userEvent.click(trigger);
  expect(screen.getByLabelText(/当前密码/)).toHaveValue("");
  expect(screen.getByLabelText(/新密码/)).toHaveValue("");
  await userEvent.type(screen.getByLabelText(/当前密码/), "another");
  await userEvent.click(screen.getByRole("button", { name: "放弃修改" }));
  expect(screen.getByLabelText(/当前密码/)).toHaveValue("");
});

it("rebases untouched and reverted dialog fields on refreshed room data", async () => {
  const submit = vi.fn(async () => undefined);
  const dialog = (title: string) => (
    <FormDialog
      id="room-19"
      title="直播间设置"
      trigger={<button>打开</button>}
      fields={[
        { name: "title", label: "直播间标题" },
        { name: "aliases", type: "json", label: "别名" },
        { name: "threshold", type: "number", label: "阈值" },
      ]}
      initial={{ title, aliases: { key: title }, threshold: 0.4 }}
      onSubmit={submit}
    />
  );
  const view = render(dialog("旧"));
  await userEvent.click(screen.getByText("打开"));
  const title = screen.getByLabelText("直播间标题");
  await userEvent.type(title, "改{Backspace}");
  expect(hasDrafts()).toBe(false);
  const threshold = screen.getByLabelText("阈值");
  await userEvent.clear(threshold);
  await userEvent.type(threshold, "0.7");
  view.rerender(dialog("新"));
  expect(title).toHaveValue("新");
  await userEvent.click(screen.getByText("保存修改"));
  expect(submit).toHaveBeenCalledWith(
    { title: "新", aliases: { key: "新" }, threshold: 0.7 },
    expect.anything(),
  );
});

it("retains the original revision until the user checks the new transcript", async () => {
  const submit = vi.fn(
    async (_body: unknown, draft: Record<string, unknown>) => {
      if (draft.expected_revision !== 2) throw new Error("版本冲突");
    },
  );
  const dialog = (revision: number) => (
    <FormDialog
      id="transcript-21"
      title="转写"
      trigger={<button>校正</button>}
      fields={[{ name: "corrected_text", label: "正文" }]}
      initial={{ corrected_text: "原文", expected_revision: revision }}
      revisionText={"版本" + revision}
      onSubmit={submit}
    />
  );
  const view = render(dialog(1));
  await userEvent.click(screen.getByText("校正"));
  await userEvent.type(screen.getByLabelText("正文"), "校正");
  view.rerender(dialog(2));
  await userEvent.click(screen.getByText("保存修改"));
  expect(submit.mock.calls[0][1].expected_revision).toBe(1);
  await userEvent.click(await screen.findByText("已核对新版，保留我的校正"));
  await userEvent.click(screen.getByText("保存修改"));
  expect(submit.mock.calls[1][1]).toMatchObject({
    expected_revision: 2,
    corrected_text: "原文校正",
  });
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

it("keeps unrelated configuration updates and asks before overwriting a changed field", async () => {
  let revision = 1;
  const writes: unknown[] = [];
  await openPage(<ConfigurationPage />, (path, init) => {
    if (path !== "/api/settings/configuration") return Response.json({});
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      if (revision === 2) {
        revision = 3;
        return Response.json({ detail: "配置变更" }, { status: 409 });
      }
    }
    return Response.json({
      revision,
      fields: [
        {
          key: "segment_duration_s",
          label: "分段时长",
          group: "recording",
          type: "integer",
          value: revision === 3 ? 120 : 60,
        },
        {
          key: "live_poll_interval_s",
          label: "轮询间隔",
          group: "recording",
          type: "integer",
          value: revision === 1 ? 5 : 8,
        },
      ],
    });
  });
  const input = await screen.findByLabelText(/分段时长/);
  await userEvent.clear(input);
  await userEvent.type(input, "90");
  revision = 2;
  await userEvent.click(screen.getByText("读取最新配置"));
  await waitFor(() => expect(screen.getByLabelText(/轮询间隔/)).toHaveValue(8));
  const save = screen.getByRole("button", { name: "保存修改" });
  await userEvent.click(save);
  expect(writes).toEqual([
    { revision: 2, values: { segment_duration_s: 90 }, reset: [], clear: [] },
  ]);
  await userEvent.click(await screen.findByText("读取最新值并核对"));
  expect(await screen.findByText(/分段时长.*120/)).toBeInTheDocument();
  expect(input).toHaveValue(90);
  expect(save).toBeDisabled();
  await userEvent.click(screen.getByText("已核对最新值，保留我的修改"));
  await userEvent.click(save);
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual({
    revision: 3,
    values: { segment_duration_s: 90 },
    reset: [],
    clear: [],
  });
});

it("protects chapter edits before changing the event list", async () => {
  const events = [{ id: 1, chapter_title: "片头" }];
  await openPage(<CollectionPage />, (path) => {
    if (path === "/api/topics/24/events/2")
      events.push({ id: 2, chapter_title: "片尾" });
    return Response.json({ events });
  });
  const input = await screen.findByLabelText("章节标题");
  const add = screen.getByRole("button", { name: "按事件 ID 添加" });
  await userEvent.click(screen.getByLabelText("选择事件 1"));
  await userEvent.type(input, "修改");
  expect(add).toBeDisabled();
  expect(screen.getByText("移出主题")).toBeDisabled();
  expect(screen.getByText("拆分 1 个事件为新主题")).toBeDisabled();
  await userEvent.click(screen.getByText("放弃章节修改"));
  expect(input).toHaveValue("片头");
  await userEvent.click(add);
  await userEvent.type(screen.getByLabelText(/事件 ID/), "2");
  await userEvent.click(screen.getByRole("button", { name: "保存修改" }));
  await screen.findByDisplayValue("片尾");
});

it.each([true, false])(
  "only closes and discards the deleted template after success (intro=%s)",
  async (intro) => {
    const path = intro ? "/api/intro-templates" : "/api/templates";
    const items = [
      { id: 2, name: "甲" },
      { id: 3, name: "乙" },
    ];
    let reads = 0;
    let denied = true;
    await openPage(<TemplatesPage intro={intro} />, (url, init) => {
      if (url === path) return Response.json(items);
      const id = Number(url.split("/").at(-1));
      if (init?.method === "DELETE") {
        if (denied)
          return Response.json({ detail: "模板使用中" }, { status: 409 });
        items.splice(
          items.findIndex((item) => item.id === id),
          1,
        );
        return Response.json({ status: "deleted" });
      }
      reads++;
      const item = items.find((item) => item.id === id);
      return item
        ? Response.json(item)
        : Response.json({ detail: "无此模板" }, { status: 404 });
    });
    await userEvent.click((await screen.findAllByText("查看与编辑"))[0]);
    await userEvent.click(await screen.findByText("编辑全部参数"));
    await userEvent.type(screen.getByRole("textbox", { name: /名称/ }), "草稿");
    await userEvent.keyboard("{Escape}");
    await userEvent.click(screen.getAllByText("删除")[0]);
    await userEvent.click(screen.getByText("确认操作"));
    await screen.findByText("模板使用中");
    await userEvent.click(screen.getByText("取消"));
    expect(screen.getByText("模板 #2")).toBeInTheDocument();
    expect(hasDrafts()).toBe(true);
    denied = false;
    await userEvent.click(screen.getAllByText("删除")[1]);
    await userEvent.click(screen.getByText("确认操作"));
    await waitFor(() => expect(screen.getAllByText("删除")).toHaveLength(1));
    expect(screen.getByText("模板 #2")).toBeInTheDocument();
    expect(hasDrafts()).toBe(true);
    await userEvent.click(screen.getByText("删除"));
    await userEvent.click(screen.getByText("确认操作"));
    await screen.findByText("还没有模板");
    expect(screen.queryByText("模板 #2")).toBeNull();
    expect(hasDrafts()).toBe(false);
    expect(reads).toBe(1);
  },
);

it.each([
  { intro: true, values: { intro_duration_s: 2 }, next: "1.5" },
  { intro: false, values: { spacing: 2 }, next: "-3" },
])(
  "rejects a blank template number and accepts a corrected value (intro=$intro)",
  async ({ intro, values, next }) => {
    const writes: unknown[] = [];
    const template = { id: 2, name: "模板", ...values };
    await openPage(<TemplatesPage intro={intro} />, (path, init) => {
      if (init?.method === "PUT") writes.push(JSON.parse(String(init.body)));
      return Response.json(path.endsWith("/2") ? template : [template]);
    });
    await userEvent.click(await screen.findByText("查看与编辑"));
    await userEvent.click(await screen.findByText("编辑全部参数"));
    const field = screen.getByRole("spinbutton");
    await userEvent.clear(field);
    await userEvent.click(screen.getByText("保存修改"));
    expect(field).toBeInvalid();
    expect(writes).toEqual([]);
    await userEvent.type(field, next);
    await userEvent.click(screen.getByText("保存修改"));
    expect(writes).toEqual([
      { name: "模板", [Object.keys(values)[0]]: Number(next) },
    ]);
  },
);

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

it.each(["separate", "combined"])(
  "discards local edits safely after release (%s)",
  async (mode) => {
    let active = true;
    let fail = mode === "combined";
    const writes: string[] = [];
    await openPage(<ReviewPage />, (path, init) => {
      if (init?.method && init.method !== "GET") writes.push(path);
      if (path === "/review/api/24/release") {
        if (fail) {
          fail = false;
          return Response.json({ detail: "释放未成功" }, { status: 409 });
        }
        active = false;
        return Response.json({});
      }
      if (path.includes("/waveform")) return Response.json({ peaks: [] });
      return Response.json({
        candidate: { id: 24 },
        viewer: { actor: "alice", blinded: true },
        workflow: {
          claim: { active, claimed_by: "alice" },
          draft: { reason: "已保存" },
        },
      });
    });
    const note = await screen.findByLabelText("审核备注");
    const button = (name: string) => screen.getByRole("button", { name });
    await userEvent.type(note, "增补");
    expect(button("删除候选")).toBeDisabled();
    if (mode === "combined") {
      await userEvent.click(button("释放并放弃本地草稿"));
      await userEvent.click(button("确认释放并放弃"));
      await screen.findByText("释放未成功");
      expect(note).toHaveValue("已保存增补");
      await userEvent.click(button("确认释放并放弃"));
    } else {
      await userEvent.click(button("释放"));
      await screen.findByText("当前候选尚未领取");
      expect(button("删除候选")).toBeDisabled();
      expect(button("保存审核草稿")).toBeDisabled();
      await userEvent.click(button("放弃本地草稿"));
      await userEvent.click(button("取消"));
      expect(note).toHaveValue("已保存增补");
      await userEvent.click(button("放弃本地草稿"));
      await userEvent.click(button("确认放弃"));
    }
    await waitFor(() => expect(button("删除候选")).toBeEnabled());
    expect(note).toHaveValue("已保存");
    expect(writes).toEqual(
      Array(mode === "combined" ? 2 : 1).fill("/review/api/24/release"),
    );
    await userEvent.click(button("删除候选"));
    await userEvent.click(button("确认删除"));
    await screen.findByText("已返回审核队列");
    expect(writes.at(-1)).toBe("/api/candidates/24");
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
              raw_size_gb: null,
              clips_size_gb: 0,
            }
          : {},
    ),
  );
  await screen.findByText("0 ms（1 次）", { selector: "dd" });
  expect(screen.getByText("暂无样本", { selector: "dd" })).toBeInTheDocument();
  expect(screen.getByText("Rust")).toBeInTheDocument();
  expect(screen.getByText("待统计")).toBeInTheDocument();
  expect(screen.getByText("0.00 GB")).toBeInTheDocument();
  await userEvent.click(screen.getByText("最近 60 次定时采样"));
  expect(screen.getAllByRole("row")).toHaveLength(61);
});
