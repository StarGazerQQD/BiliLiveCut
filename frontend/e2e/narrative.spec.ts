import { expect, test } from "@playwright/test";
import type { components } from "../src/api/schema.js";

test("跨片预览、并发修剪与按修订下载工程", async ({ page }) => {
  type Range = components["schemas"]["CutRange"];
  let revision = 0;
  let ranges: Range[] = [];
  let conflict = true;
  let downloaded = "";
  function view(rows: Range[], version: number) {
    let frames = 0;
    const pieces = rows.map((r, item) => {
      const source_in = Math.round((r.start_us * 30) / 1e6);
      const sequence_in = frames;
      frames += Math.round((r.end_us * 30) / 1e6) - source_in;
      const segment_id = r.label === "回应" ? 72 : 71;
      return {
        item,
        session_id: 7,
        segment_id,
        source_in,
        sequence_in,
        sequence_out: frames,
        media_url: `/api/sessions/7/segments/${segment_id}/source`,
        status: "located",
      };
    });
    return {
      draft: { revision: version, ranges: rows },
      fps: 30,
      frames,
      pieces,
      cues:
        frames > 21
          ? [{ kind: "interaction", start: 21, end: 21, text: "点歌" }]
          : [],
      unindexed_sessions: [],
    };
  }
  await page.route("**/api/sessions/7/chapters", (r) =>
    r.fulfill({
      json: {
        basis: "fixture",
        edition: { revision: 0, chapters: [] },
        locations: [],
      },
    }),
  );
  await page.route("**/api/history/sessions", (r) =>
    r.fulfill({ json: [{ session_id: 7, name: "测试直播" }] }),
  );
  await page.route("**/api/sessions/7/narrative**", async (r) => {
    const u = new URL(r.request().url());
    if (u.pathname.endsWith("/project")) {
      downloaded = u.searchParams.get("revision") || "";
      await r.fulfill({ contentType: "application/zip", body: "PK" });
      return;
    }
    if (r.request().method() === "GET") {
      await r.fulfill({ json: view(ranges, revision) });
      return;
    }
    const body = r.request().postDataJSON() as {
      ranges: Range[];
      revision: number;
    };
    if (u.pathname.endsWith("/preview")) {
      await r.fulfill({ json: view(body.ranges, body.revision) });
      return;
    }
    if (conflict) {
      conflict = false;
      revision = 1;
      ranges = [{ ...body.ranges[0], end_us: 2_900_000 }];
      await r.fulfill({ status: 409, json: { detail: "草稿已变化" } });
      return;
    }
    expect(body.revision).toBe(revision);
    ranges = body.ranges;
    revision++;
    await r.fulfill({ json: view(ranges, revision) });
  });
  await page.goto("/sessions?session=7");
  await page.getByLabel("账号", { exact: true }).fill("admin");
  await page
    .getByLabel("密码", { exact: true })
    .fill("browser-fixture-password");
  await page.getByRole("button", { name: "进入工作台" }).click();
  await page.getByText("多段剪辑草稿", { exact: true }).click();
  for (const [name, start, end] of [
    ["点歌", "2.5", "3"],
    ["回应", "1.2", "1.7"],
    ["待删除", "0", "1"],
  ]) {
    await page.getByLabel("片段名称", { exact: true }).fill(name);
    await page.getByLabel("入点（场次秒）").fill(start);
    await page.getByLabel("出点（场次秒）").fill(end);
    await page.getByRole("button", { name: "加入草稿" }).click();
  }
  const row = page
    .getByRole("listitem")
    .filter({ has: page.getByLabel("片段 3 名称") });
  await row.getByRole("button", { name: "上移" }).click();
  await expect(page.getByLabel("片段 2 名称")).toHaveValue("待删除");
  await page
    .getByRole("listitem")
    .filter({ has: page.getByLabel("片段 2 名称") })
    .getByRole("button", { name: "移除" })
    .click();
  await page.getByRole("button", { name: "预览顺序" }).click();
  const player = page.getByLabel("多段草稿预览");
  await expect(player).toHaveJSProperty("currentTime", 2.5);
  await page.getByText("剪辑点与弹幕标记", { exact: true }).click();
  await page.getByRole("button", { name: "第 21 帧 · 弹幕 · 点歌" }).click();
  await expect(player).toHaveAttribute(
    "src",
    "/api/sessions/7/segments/72/source",
  );
  await expect(player).toHaveJSProperty("currentTime", 1.4);
  await page.getByRole("button", { name: "保存多段草稿" }).click();
  await expect(page.getByText(/点歌 · 场次 7 · 2.5–2.9 秒/)).toBeVisible();
  await expect(page.getByLabel("片段 1 出点")).toHaveValue("3");
  await page.getByRole("button", { name: "核对后保留我的编辑" }).click();
  await page.getByRole("button", { name: "保存多段草稿" }).click();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 Shotcut 工程" }).click();
  expect((await download).suggestedFilename()).toBe("session-7-edit.zip");
  expect(downloaded).toBe("2");
});
