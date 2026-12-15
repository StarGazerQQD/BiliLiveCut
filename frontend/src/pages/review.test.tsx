import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { ReviewPage } from "./review";

afterEach(() => vi.unstubAllGlobals());

async function editor() {
  const start = "2026-01-01T00:00:10+00:00";
  const end = "2026-01-01T00:00:30+00:00";
  let adjusted = start;
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        username: "alice",
        role: "reviewer",
      });
    if (path.endsWith("/adjust")) {
      const delta = JSON.parse(String(init?.body)).adjust_s;
      adjusted = new Date(Date.parse(start) + delta * 1000).toISOString();
    }
    if (path.endsWith("/undo")) adjusted = start;
    if (path.includes("/waveform"))
      return Response.json({ peaks: [0.1], duration_s: 20 });
    return Response.json({
      candidate: { id: 22, start_ts: start, end_ts: end, session_id: 7 },
      viewer: { actor: "alice", blinded: true },
      workflow: {
        claim: { active: true, claimed_by: "alice" },
        can_undo: true,
      },
      boundary: { adjusted_start_ts: adjusted, adjusted_end_ts: end },
      preview_url: "/review/api/22/preview",
      media_url: "/api/clips/42/video",
    });
  });
  vi.stubGlobal("fetch", fetcher);
  await refreshAuth();
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/review/22"]}>
        <Routes>
          <Route path="/review/:id" element={<ReviewPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByLabelText("调整秒数");
  const video = () => view.container.querySelector("video");
  return {
    video,
    fetcher,
    close: () => {
      view.unmount();
      client.clear();
    },
  };
}

it("keeps a signed offset draft and only submits a valid numeric offset", async () => {
  const { fetcher, close } = await editor();
  const input = screen.getByLabelText("调整秒数");
  const move = screen.getByRole("button", { name: "移动 3 秒" });
  await userEvent.clear(input);
  expect(move).toBeDisabled();
  await userEvent.type(input, "-901");
  expect(input).toHaveValue(-901);
  expect(move).toBeDisabled();
  await userEvent.clear(input);
  await userEvent.type(input, "-5.2");
  expect(input).toHaveValue(-5.2);
  await userEvent.click(move);
  await waitFor(() =>
    expect(
      fetcher.mock.calls.find(([path]) => path.endsWith("/adjust")),
    ).toBeDefined(),
  );
  const request = fetcher.mock.calls.find(([path]) => path.endsWith("/adjust"));
  expect(JSON.parse(String(request?.[1]?.body)).adjust_s).toBe(-5.2);
  close();
});

it("reloads the preview and waveform for the same bounds and restores the clip on undo", async () => {
  const { video, fetcher, close } = await editor();
  const original = video();
  expect(original).toHaveAttribute("src", "/api/clips/42/video");
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([path]) => path.includes("/waveform?") && path.includes("clip_id=42"),
      ),
    ).toBe(true),
  );
  await userEvent.click(screen.getByRole("button", { name: "移动 3 秒" }));
  await waitFor(() =>
    expect(video()?.getAttribute("src")).toMatch(
      /^\/review\/api\/22\/preview\?start=/,
    ),
  );
  expect(video()).not.toBe(original);
  const suffix = video()?.getAttribute("src")?.split("?")[1];
  await waitFor(() =>
    expect(fetcher.mock.calls.map(([path]) => path)).toContain(
      "/review/api/22/waveform?" + suffix,
    ),
  );
  await userEvent.click(screen.getByRole("button", { name: "撤销最近操作" }));
  await waitFor(() =>
    expect(video()).toHaveAttribute("src", "/api/clips/42/video"),
  );
  close();
});
