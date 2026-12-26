import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { SingingStream } from "./singing-stream";

afterEach(() => vi.unstubAllGlobals());

it("按需读取歌回，作业完成后可复制歌单并从本场次下载", async () => {
  const user = userEvent.setup();
  let count = 0;
  let done = false;
  const path = "/api/sessions/6/singing-stream";
  const playlist = "00:00 《月光》";
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url === "/auth/status")
      return Response.json({
        authenticated: true,
        role: "admin",
        enabled: true,
        username: "admin",
      });
    if (url === "/api/jobs/song") {
      done = true;
      return Response.json({ status: "succeeded" });
    }
    if (url !== path) throw new Error("意外地址");
    if (init?.method === "POST")
      return Response.json({ status: "accepted", job: { id: "song" } });
    count++;
    return Response.json(
      done
        ? {
            session_id: 6,
            export_id: "abc-1",
            tracks: [
              {
                title: "月光",
                start_s: 3,
                end_s: 70,
                source: "报幕",
                evidence: "音乐候选",
              },
            ],
            playlist,
            missing_transcripts: 1,
          }
        : null,
    );
  });
  await refreshAuth();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SingingStream sid={6} />
    </QueryClientProvider>,
  );
  expect(count).toBe(0);
  await user.click(screen.getByText("歌回切歌与歌单"));
  await waitFor(() => expect(count).toBe(1));
  await user.click(screen.getByText("导出歌回"));
  await user.click(await screen.findByText("确认操作"));
  expect(await screen.findByText("FLAC")).toHaveAttribute(
    "href",
    path + "/abc-1/1/flac",
  );
  expect(screen.getByText("下载总集")).toHaveAttribute(
    "href",
    path + "/abc-1/0/mp4",
  );
  expect(screen.getByText(/已跳过 1 个/)).toBeVisible();
  await user.click(screen.getByText("复制空降歌单"));
  expect(await navigator.clipboard.readText()).toBe(playlist);
});
