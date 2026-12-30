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
  const preview = `blob:${location.origin}/b8183e11-74f5-4f93-9495-0188342e36fd`;
  class LocalURL extends URL {
    static override createObjectURL = () => preview;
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
  const bounds = vi
    .spyOn(field, "getBoundingClientRect")
    .mockReturnValue(new DOMRect(10, 10, 400, 200));
  const attempt = () => {
    fireEvent.pointerDown(field, {
      button: 0,
      pointerId: 1,
      clientX: 10,
      clientY: 10,
    });
    fireEvent.pointerUp(field, { pointerId: 1, clientX: 150, clientY: 120 });
    expect(field.setPointerCapture).not.toHaveBeenCalled();
    expect(screen.getByRole("spinbutton", { name: "左（%）" })).toHaveValue(
      null,
    );
  };
  attempt();
  const video = document.querySelector("video")!;
  Object.defineProperties(video, {
    videoWidth: { value: 1920 },
    videoHeight: { value: 1080 },
  });
  fireEvent.loadedMetadata(video);
  bounds.mockReturnValueOnce(new DOMRect(10, 10, 0, 0));
  attempt();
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
  expect(release).toHaveBeenCalledWith(preview);
  expect(fetcher).not.toHaveBeenCalled();
});

it("only attaches local video object URLs and releases each selection on replacement, failure and close", async () => {
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  const release = vi.fn();
  const first = `blob:${location.origin}/f5e99900-0031-408a-87f5-b53bef41ba96`;
  const second = `blob:${location.origin}/39e9ca3a-39cb-494d-9cb4-a0fb893ef4b8`;
  const third = `blob:${location.origin}/abbf1c9e-bdcc-416f-ad1c-29d5d3ba3191`;
  const create = vi
    .fn()
    .mockReturnValueOnce("https://other.invalid/video.mp4")
    .mockReturnValueOnce("blob:https://other.invalid/video")
    .mockReturnValueOnce(first)
    .mockReturnValueOnce(second)
    .mockReturnValueOnce(third);
  class LocalURL extends URL {
    static override createObjectURL = create;
    static override revokeObjectURL = release;
  }
  vi.stubGlobal("URL", LocalURL);
  const view = render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomCard room={{ id: 39, running: false }} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "竖屏制作" }));
  await userEvent.selectOptions(
    screen.getByRole("combobox", { name: "画面布局" }),
    "split",
  );
  const input = screen.getByLabelText(/选择本地视频预览/);
  const user = userEvent.setup({ applyAccept: false });
  const selectVideo = () =>
    user.upload(input, new File(["video"], "local.mp4", { type: "video/mp4" }));
  await user.upload(
    input,
    new File(["text"], "file.txt", { type: "text/plain" }),
  );
  expect(create).not.toHaveBeenCalled();
  expect(screen.getByRole("alert")).toBeVisible();
  for (const invalid of [
    "https://other.invalid/video.mp4",
    "blob:https://other.invalid/video",
  ]) {
    await selectVideo();
    expect(screen.getByRole("alert")).toBeVisible();
    expect(document.querySelector("video")).toBeNull();
    expect(release).toHaveBeenCalledWith(invalid);
  }
  await selectVideo();
  expect(document.querySelector("video")).toHaveAttribute("src", first);
  await selectVideo();
  expect(release).toHaveBeenCalledWith(first);
  const player = document.querySelector("video")!;
  expect(player).toHaveAttribute("src", second);
  fireEvent.error(player);
  expect(screen.getByRole("alert")).toBeVisible();
  expect(release).toHaveBeenCalledWith(second);
  await selectVideo();
  expect(document.querySelector("video")).toHaveAttribute("src", third);
  fireEvent.loadedMetadata(document.querySelector("video")!);
  expect(screen.getByRole("alert")).toBeVisible();
  expect(screen.queryByTestId("portrait-frame")).toBeNull();
  expect(release).toHaveBeenCalledWith(third);
  view.unmount();
  expect(release.mock.calls.map(([url]) => url).slice(-3)).toEqual([
    first,
    second,
    third,
  ]);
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
  fill("左（%）", 5);
  expect(screen.getByRole("spinbutton", { name: "宽（%）" })).toHaveValue(95);
  fill("左（%）", 50);
  expect(screen.getByRole("spinbutton", { name: "宽（%）" })).toHaveValue(50);
  fill("上（%）", 10);
  expect(screen.getByRole("spinbutton", { name: "高（%）" })).toHaveValue(90);
  fill("上（%）", 0);
  expect(save).toBeEnabled();
  fill("宽（%）", 51);
  expect(save).toBeDisabled();
  const layout = screen.getByRole("combobox", { name: "画面布局" });
  await userEvent.selectOptions(layout, "blur");
  expect(save).toBeDisabled();
  await userEvent.selectOptions(layout, "split");
  await userEvent.click(screen.getByRole("button", { name: /主画面 · 下方/ }));
  await userEvent.clear(screen.getByRole("spinbutton", { name: "宽（%）" }));
  expect(screen.getByRole("spinbutton", { name: "左（%）" })).toHaveValue(50);
  expect(screen.getByRole("spinbutton", { name: "宽（%）" })).toHaveValue(null);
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
