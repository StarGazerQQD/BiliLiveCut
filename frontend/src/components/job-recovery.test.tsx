import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { StorageRebuild } from "./storage-rebuild";
import { EditorialReanalysis } from "./editorial-reanalysis";

afterEach(() => vi.unstubAllGlobals());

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
