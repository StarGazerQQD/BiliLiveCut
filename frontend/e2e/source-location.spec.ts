import { expect, test } from "@playwright/test";

test("seeks each source segment in its own time coordinates and preserves a gap", async ({
  page,
}) => {
  // 此处使用 4 秒的真实测试视频，通过隔离服务的 Basic 鉴权进入原生播放器。
  const source = (
    id: number,
    fileStart: number,
    sessionStart: number,
    end: number,
  ) => ({
    status: "located",
    segment_id: id,
    file_name: `file-${id}.mkv`,
    source_start_s: fileStart,
    source_end_s: fileStart + end - sessionStart,
    session_start_s: sessionStart,
    session_end_s: end,
    media_url: `/api/sessions/7/segments/${id}/source`,
    reconnect: id === 72,
  });
  await page.route("**/api/sessions/7/timeline?**", (route) =>
    route.fulfill({
      json: {
        session: { session_id: 7 },
        counts: { visible: 1 },
        points: [
          {
            key: "window-22",
            title: "跨段事件",
            source_location: {
              evidence_id: "sample-event",
              session_id: 7,
              status: "partial",
              time_basis: "event_window",
              session_start_s: 70.5,
              session_end_s: 75,
              spans: [
                source(71, 2.5, 70.5, 72),
                { status: "gap", session_start_s: 72, session_end_s: 74 },
                source(72, 0, 74, 75),
              ],
            },
          },
        ],
      },
    }),
  );
  await page.goto("/sessions?session=7");
  await page.getByLabel("账号", { exact: true }).fill("admin");
  await page
    .getByLabel("密码", { exact: true })
    .fill("browser-fixture-password");
  await page.getByRole("button", { name: "进入工作台" }).click();
  await page.getByRole("button", { name: "原片定位" }).click();
  const dialog = page.getByRole("dialog");
  const player = dialog.getByLabel("定位到原片");
  await expect(player).toHaveJSProperty("currentTime", 2.5);
  const gap = dialog.getByRole("listitem").filter({ hasText: "缺少原片" });
  await expect(gap).toContainText("72–74 秒");
  await expect(gap.getByRole("button")).toHaveCount(0);
  await dialog.getByRole("button", { name: "定位到分段 #72" }).click();
  await expect(player).toHaveAttribute(
    "src",
    "/api/sessions/7/segments/72/source",
  );
  await expect(player).toHaveJSProperty("duration", 4);
  await expect(player).toHaveJSProperty("currentTime", 0);
  await expect(dialog.getByText(/重连后的首段/)).toBeVisible();
});
