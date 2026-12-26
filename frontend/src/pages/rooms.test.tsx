import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { RoomCard } from "./rooms";

afterEach(() => vi.unstubAllGlobals());

it("converts reverse pointer drags to relative regions and releases the local video", async () => {
  const release = vi.fn();
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  class LocalURL extends URL {
    static override createObjectURL = () => "blob:preview";
    static override revokeObjectURL = release;
  }
  vi.stubGlobal("URL", LocalURL);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard room={{ id: 39, running: false }} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "竖屏制作" }));
  const select = screen.getByRole("combobox", { name: "画面布局" });
  await userEvent.selectOptions(select, "split");
  await userEvent.upload(
    screen.getByLabelText(/选择本地视频预览/),
    new File(["video"], "video.mp4", { type: "video/mp4" }),
  );
  const field = screen.getByTestId("portrait-frame");
  field.setPointerCapture = vi.fn();
  vi.spyOn(field, "getBoundingClientRect").mockReturnValue(
    new DOMRect(10, 10, 400, 200),
  );
  fireEvent.pointerDown(field, {
    button: 0,
    pointerId: 7,
    clientX: 310,
    clientY: 110,
  });
  fireEvent.pointerUp(field, { pointerId: 7, clientX: 110, clientY: 0 });
  expect(screen.getByRole("spinbutton", { name: "左（%）" })).toHaveValue(25);
  expect(screen.getByRole("spinbutton", { name: "宽（%）" })).toHaveValue(50);
  expect(screen.getByRole("spinbutton", { name: "高（%）" })).toHaveValue(50);
  await userEvent.selectOptions(select, "blur");
  expect(release).toHaveBeenCalledWith("blob:preview");
  expect(fetcher).not.toHaveBeenCalled();
});

it("saves a separate portrait layout with two bounded regions and keeps a failed edit", async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json({ detail: "暂时无法写入" }, { status: 400 }),
    )
    .mockResolvedValueOnce(Response.json({ ok: true }));
  vi.stubGlobal("fetch", fetcher);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard
          room={{
            id: 25,
            platform: "local",
            running: false,
            room_config: { hotwords: ["保留"] },
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "竖屏制作" }));
  await userEvent.selectOptions(
    screen.getByRole("combobox", { name: "画面布局" }),
    "split",
  );
  const save = screen.getByRole("button", { name: "保存竖屏设置" });
  expect(save).toBeDisabled();
  const fill = (name: string, value: number) =>
    fireEvent.change(screen.getByRole("spinbutton", { name }), {
      target: { value: String(value) },
    });
  fill("宽（%）", 50);
  await userEvent.click(screen.getByRole("button", { name: /主画面 · 下方/ }));
  fill("左（%）", 50);
  expect(save).toBeDisabled();
  fill("宽（%）", 50);
  await userEvent.click(screen.getByLabelText("字幕版逐词高亮"));
  await userEvent.click(save);
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(screen.getByRole("spinbutton", { name: "左（%）" })).toHaveValue(50);
  await userEvent.click(save);
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(fetcher.mock.calls[1][0]).toBe("/api/rooms/25");
  expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({
    room_config: {
      portrait: {
        mode: "split",
        upper: { x: 0, y: 0, w: 5000, h: 10000 },
        lower: { x: 5000, y: 0, w: 5000, h: 10000 },
        karaoke: true,
        hook: false,
        cover: false,
      },
    },
  });
});

it("resumes recording with an explicit start request", async () => {
  const fetcher = vi.fn(async (_path: string, _init?: RequestInit) =>
    Response.json({ status: "starting" }),
  );
  vi.stubGlobal("fetch", fetcher);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard
          room={{ id: 25, running: false, recording_state: "paused" }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "更多直播间操作" }));
  await userEvent.click(await screen.findByText("继续录制"));
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      "/api/rooms/25/resume",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ produce: false }),
      }),
    ),
  );
});

it.each([
  ["stopped", "stopped", "已停止", "已暂停"],
  ["force_stopped", "force_stopped", "已强制停止", "已暂停"],
  ["paused", "manual_paused", "已暂停", "已停止"],
])("distinguishes explicit %s control", (recording, monitor, label, other) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard
          room={{
            id: 1,
            running: false,
            recording_state: recording,
            monitor: { state: monitor },
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByText(label)).toBeInTheDocument();
  expect(screen.queryByText(other)).not.toBeInTheDocument();
});

it.each([
  ["reconnecting", "重连中"],
  ["stopping", "正在停止"],
  ["finalizing", "收尾中"],
])("keeps the active recorder's %s state", (state, label) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard room={{ id: 1, running: true, recording_state: state }} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByText(label)).toBeInTheDocument();
  expect(screen.queryByText("录制中")).not.toBeInTheDocument();
});

it.each([
  ["cooldown", "冷却后恢复"],
  ["action_required", "需要处理"],
  ["manual_paused", "已暂停"],
])("shows the %s reason without claiming to record", (state, label) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard
          room={{
            id: 1,
            running: false,
            recording_state: "error",
            recording_message: "保留的录制失败原因",
            monitor: { state, retry_in_s: 12 },
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByText(label)).toBeInTheDocument();
  expect(screen.getByText("保留的录制失败原因")).toBeInTheDocument();
  if (state === "cooldown") {
    expect(
      screen.getByText("约 12 秒后复核直播状态并尝试恢复"),
    ).toBeInTheDocument();
  }
});
