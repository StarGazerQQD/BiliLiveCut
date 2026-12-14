import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { StorageRebuild } from "./storage-rebuild";
import { EditorialReanalysis } from "./editorial-reanalysis";
import { TrendsPage } from "@/pages/operations";
import { toast } from "sonner";

afterEach(() => vi.unstubAllGlobals());
afterEach(() => vi.restoreAllMocks());

it("区分采集受理和执行失败，查询重试不重复提交", async () => {
  const success = vi.spyOn(toast, "success");
  const info = vi.spyOn(toast, "info");
  let submitted = 0;
  let reads = 0;
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        role: "admin",
        username: "admin",
      });
    if (path === "/api/trends/collect") {
      submitted++;
      return Response.json({ status: "accepted", job: { id: "collect" } });
    }
    if (path === "/api/jobs/collect")
      return ++reads === 1
        ? Response.json({ detail: "暂不可见" }, { status: 404 })
        : Response.json({ status: "failed", error: "采集服务离线" });
    return Response.json({ enabled: true, keywords: [] });
  });
  await refreshAuth();
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TrendsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "立即采集" }),
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "保存修改" }),
  );
  const retry = await screen.findByRole("button", { name: "重新读取状态" });
  expect(info).toHaveBeenCalledWith("后台作业已受理");
  expect(success).not.toHaveBeenCalled();
  await userEvent.click(retry);
  expect(await screen.findByText(/采集服务离线/)).toBeVisible();
  expect(submitted).toBe(1);
  expect(reads).toBe(2);
  view.unmount();
  client.clear();
});

it.each(["storage", "editorial"])(
  "unlocks %s after a terminal polling error without submitting again",
  async (kind) => {
    let submitted = 0;
    let reads = 0;
    vi.stubGlobal("fetch", async (path: string) => {
      if (path === "/auth/status")
        return Response.json({
          enabled: true,
          authenticated: true,
          role: "admin",
          username: "admin",
        });
      if (path.endsWith("/preview"))
        return Response.json({
          total: 1,
          targets: [{ key: "target" }],
          fingerprint: "one",
        });
      if (path === "/api/jobs/demo")
        return ++reads === 1
          ? Response.json(
              { detail: "作业不可见" },
              { status: kind === "storage" ? 404 : 403 },
            )
          : Response.json({ status: "running" });
      submitted++;
      return Response.json(
        kind === "storage"
          ? { job: { id: "demo", status: "queued" } }
          : { job_id: "demo", status_url: "/api/jobs/demo", status: "queued" },
        { status: 202 },
      );
    });
    await refreshAuth();
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          {kind === "storage" ? (
            <StorageRebuild />
          ) : (
            <EditorialReanalysis sessionId={5} />
          )}
        </MemoryRouter>
      </QueryClientProvider>,
    );
    if (kind === "storage") {
      await userEvent.click(screen.getByText("从历史文件重建媒体库"));
      await userEvent.type(
        screen.getByLabelText("来源 storage 目录"),
        "/fixture",
      );
    }
    const button = screen.getByRole("button", {
      name: kind === "storage" ? "生成新库" : "预览分析对象",
    });
    await userEvent.click(button);
    if (kind === "editorial") {
      await userEvent.click(
        await screen.findByRole("button", { name: "确认重新分析" }),
      );
      await userEvent.click(
        await screen.findByRole("button", { name: "确认操作" }),
      );
    }
    const retry = await screen.findByRole("button", { name: "重新读取状态" });
    expect(button).toBeEnabled();
    expect(screen.getByText(/作业不可见/)).toBeVisible();
    await userEvent.click(retry);
    await waitFor(() => expect(button).toBeDisabled());
    expect(reads).toBe(2);
    expect(submitted).toBe(1);
    view.unmount();
    client.clear();
  },
);
