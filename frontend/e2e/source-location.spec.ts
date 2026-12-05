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

test("从一笔互动回看原片并跳到另一场的回应", async ({ page }) => {
  const sourceId = "1".repeat(64);
  const targetId = "2".repeat(64);
  const hit = (sid: number, id: string, text: string) => ({
    session_id: sid,
    record: {
      community: "同一直播间",
      active: true,
      event: {
        id,
        kind: sid === 7 ? "sc" : "speech",
        text,
        occurred: "2026-01-01T00:00:02.500Z",
        precision: sid === 7 ? "point" : "segment",
      },
    },
  });
  const source = {
    hit: hit(7, sourceId, "想听春日"),
    location: {
      evidence_id: sourceId,
      session_id: 7,
      status: "located",
      time_basis: "platform_event",
      session_start_s: 2.5,
      session_end_s: 2.5,
      spans: [
        {
          status: "located",
          segment_id: 71,
          file_name: "sample.mp4",
          source_start_s: 2.5,
          source_end_s: 2.5,
          session_start_s: 2.5,
          session_end_s: 2.5,
          media_url: "/api/sessions/7/segments/71/source",
          reconnect: false,
        },
      ],
    },
  };
  const target = { hit: hit(8, targetId, "现在来唱春日"), location: null };
  const edge = {
    id: "3".repeat(64),
    source: sourceId,
    target: targetId,
    relation: "fulfillment",
    strength: "possible",
    reason: "作品名相同",
    state: "pending",
    version: 1,
  };
  for (const endpoint of [source, target]) {
    const sid = endpoint.hit.session_id;
    await page.route(`**/api/sessions/${sid}/timeline?**`, (route) =>
      route.fulfill({
        json: {
          session: { session_id: sid },
          counts: { visible: 0 },
          points: [],
        },
      }),
    );
    await page.route(`**/api/sessions/${sid}/interactions?**`, (route) =>
      route.fulfill({
        json: {
          index: {
            archive: "available",
            observations: 1,
            covered: 1,
            total_segments: 1,
            missing_sequences: [],
          },
          total: 1,
          items: [endpoint.hit],
        },
      }),
    );
    await page.route(
      `**/api/sessions/${sid}/interactions/${endpoint.hit.record.event.id}`,
      (route) =>
        route.fulfill({
          json: {
            selected: endpoint,
            links: [{ edge, source, target }],
          },
        }),
    );
  }
  await page.goto(`/sessions?session=7&interaction=${sourceId}`);
  await page.getByLabel("账号", { exact: true }).fill("admin");
  await page
    .getByLabel("密码", { exact: true })
    .fill("browser-fixture-password");
  await page.getByRole("button", { name: "进入工作台" }).click();
  const review = page.getByRole("article").filter({ hasText: "作品名相同" });
  await expect(review).toContainText("履约 · 待确认");
  await review.getByRole("button", { name: "原片定位" }).click();
  await expect(
    page.getByRole("dialog").getByLabel("定位到原片"),
  ).toHaveJSProperty("currentTime", 2.5);
  await page.keyboard.press("Escape");
  await review.getByRole("link", { name: "场次 #8" }).click();
  await expect(page).toHaveURL(
    new RegExp(`session=8&interaction=${targetId}$`),
  );
  await expect(
    page.getByText("仅有分段级时间，播放从整段开始。").first(),
  ).toBeVisible();
});
