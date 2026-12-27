import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { PublishSchedule } from "./publish-schedule";

afterEach(() => vi.unstubAllGlobals());
it("schedules the selected order only after confirmation and submits local times in UTC", async () => {
  const user = userEvent.setup();
  const refresh = vi.fn();
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (init.method === "POST") {
      const plan = JSON.parse(String(init.body));
      expect(plan.clips).toEqual([4, 2]);
      expect(plan.targets).toEqual(["douyin"]);
      expect(plan.times.map((t: string) => new Date(t).getHours())).toEqual([
        12, 18,
      ]);
      expect(plan.times[0]).toMatch(/Z$/);
      return Response.json([10, 11]);
    }
    return Response.json(
      url.includes("clips?")
        ? [
            { id: 2, title: "甲" },
            { id: 4, title: "乙" },
          ]
        : ["douyin"],
    );
  });
  vi.stubGlobal("fetch", fetch);
  render(<PublishSchedule refresh={refresh} />);
  await user.click(screen.getByText("错峰投稿"));
  await user.click(screen.getByText("加载成片和平台"));
  await user.click(await screen.findByLabelText("douyin"));
  await user.click(screen.getByLabelText(/乙/));
  await user.click(screen.getByLabelText(/甲/));
  await user.click(screen.getByText("确认排班"));
  expect(fetch).toHaveBeenCalledTimes(2);
  await user.click(await screen.findByText("确认操作"));
  expect(await screen.findByText("已预约 2 次投稿")).toBeInTheDocument();
  expect(refresh).toHaveBeenCalledOnce();
});
