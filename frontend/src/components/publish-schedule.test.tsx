import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { PublishSchedule } from "./publish-schedule";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

async function openSchedule() {
  const user = userEvent.setup();
  const refresh = vi.fn();
  const fetch = vi.fn(async (url: string) =>
    Response.json(
      url.includes("clips?")
        ? [
            { id: 2, title: "甲" },
            { id: 4, title: "乙" },
            { id: 8, title: "丙" },
          ]
        : ["douyin"],
    ),
  );
  vi.stubGlobal("fetch", fetch);
  render(<PublishSchedule refresh={refresh} />);
  await user.click(screen.getByText("错峰投稿"));
  await user.click(screen.getByText("加载成片和平台"));
  await user.click(await screen.findByLabelText("douyin"));
  await user.click(screen.getByLabelText(/乙/));
  return { user, fetch, refresh };
}

function slot(id: number) {
  return screen.getByLabelText<HTMLInputElement>(
    new RegExp("成片 #" + id + " 投稿时间"),
  );
}

it("keeps edited times and adds the next local slot after the latest selection", async () => {
  const { user } = await openSchedule();
  await user.click(screen.getByLabelText(/甲/));
  const kept = slot(2).value;
  await user.click(screen.getByLabelText(/乙/));
  await user.click(screen.getByLabelText(/乙/));
  expect(slot(2)).toHaveValue(kept);
  expect(slot(4)).toHaveValue(kept.slice(0, 10) + "T21:00");
  const edited = "2084-01-31T21:00";
  fireEvent.change(slot(4), { target: { value: edited } });
  await user.click(screen.getByLabelText(/丙/));
  expect(slot(4)).toHaveValue(edited);
  expect(slot(8)).toHaveValue("2084-02-01T12:00");
});

it("shows the UTC offset of the selected local time in the dialog", async () => {
  const { user } = await openSchedule();
  await user.click(screen.getByLabelText(/甲/));
  fireEvent.change(slot(4), { target: { value: "2084-01-15T12:00" } });
  fireEvent.change(slot(2), { target: { value: "2084-07-15T12:00" } });
  const times = [slot(4).value, slot(2).value];
  await user.click(screen.getByText("确认排班"));
  await screen.findByText("确认操作");
  for (const time of times) {
    const offset = -new Date(time).getTimezoneOffset();
    const hours = String(Math.floor(Math.abs(offset) / 60)).padStart(2, "0");
    const minutes = String(Math.abs(offset) % 60).padStart(2, "0");
    expect(screen.getByRole("alertdialog")).toHaveTextContent(
      time.replace("T", " ") +
        " UTC" +
        (offset < 0 ? "-" : "+") +
        hours +
        ":" +
        minutes,
    );
  }
});

it("allows a one-minute gap and blocks duplicate or empty slots", async () => {
  const { user } = await openSchedule();
  fireEvent.change(slot(4), { target: { value: "2084-01-15T17:59" } });
  await user.click(screen.getByLabelText(/甲/));
  expect(slot(2)).toHaveValue("2084-01-15T18:00");
  expect(screen.getByText("确认排班")).toBeEnabled();
  fireEvent.change(slot(2), { target: { value: slot(4).value } });
  expect(screen.getByText("确认排班")).toBeDisabled();
  fireEvent.change(slot(2), { target: { value: "" } });
  expect(screen.getByText("确认排班")).toBeDisabled();
});

it("does not submit a different instant after changing time zones", async () => {
  vi.stubEnv("TZ", "America/New_York");
  const { user, fetch } = await openSchedule();
  fireEvent.change(slot(4), { target: { value: "2084-01-15T17:59" } });
  await user.click(screen.getByText("确认排班"));
  expect(await screen.findByRole("alertdialog")).toHaveTextContent("UTC-05:00");
  vi.stubEnv("TZ", "Asia/Kathmandu");
  await user.click(screen.getByText("确认操作"));
  expect(await screen.findByRole("alert")).toHaveTextContent("时区");
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("keeps the entire appointment window within supported UTC dates", async () => {
  vi.stubEnv("TZ", "Etc/UTC");
  await openSchedule();
  fireEvent.change(slot(4), { target: { value: "9999-12-31T23:44" } });
  expect(screen.getByText("确认排班")).toBeEnabled();
  fireEvent.change(slot(4), { target: { value: "9999-12-31T23:45" } });
  expect(screen.getByText("确认排班")).toBeDisabled();
});

it("rejects a slot expiring inside the confirmation dialog", async () => {
  const { user, fetch, refresh } = await openSchedule();
  const when = new Date(slot(4).value);
  await user.click(screen.getByText("确认排班"));
  await screen.findByText("确认操作");
  vi.spyOn(Date, "now").mockReturnValue(when.getTime());
  await user.click(screen.getByText("确认操作"));
  expect(await screen.findByRole("alert")).toHaveTextContent("未来");
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(refresh).not.toHaveBeenCalled();
});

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
