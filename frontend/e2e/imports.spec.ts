import { test, expect } from "@playwright/test";

test("batch imports retain matching and acknowledged files across retry and navigation", async ({
  page,
}) => {
  const records = new Map<string, Record<string, unknown>>();
  const uploaded: string[] = [];
  const commentBodies: string[] = [];
  const submitted: string[] = [];
  let fail = true;
  await page.route("**/*", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!path.startsWith("/api/") && !path.startsWith("/auth/"))
      return route.continue();
    let data: unknown = [];
    if (path === "/auth/status") data = { enabled: false };
    if (path === "/api/dashboard")
      data = { rooms: [], live_sources: [], counts: {} };
    if (path === "/api/jobs") data = { jobs: [] };
    if (path === "/api/recording-imports") {
      if (request.method() === "POST") {
        const declaration = request.postDataJSON() as Record<string, unknown>;
        const id = String(declaration.request_id);
        data = { ...declaration, id };
        records.set(id, data as Record<string, unknown>);
      } else
        data = {
          imports: [...records.values()],
          max_video_bytes: 10000,
          max_comment_bytes: 10000,
        };
    } else if (path.startsWith("/api/recording-imports/")) {
      const [, , , id, operation, kind] = path.split("/");
      const record = records.get(id)!;
      if (operation === "files") {
        uploaded.push(`${record.video_name}:${kind}`);
        if (kind === "comments")
          commentBodies.push(request.postDataBuffer()!.toString());
        if (record.video_name === "录像10.mp4" && kind === "comments" && fail) {
          fail = false;
          return route.fulfill({
            status: 503,
            json: { detail: "测试连接中断" },
          });
        }
        record[`${kind}_uploaded`] = true;
        data = record;
      } else {
        submitted.push(String(record.video_name));
        record.sealed = true;
        data = { job: { id: `job-${id}`, status: "queued" } };
      }
    }
    await route.fulfill({ json: data });
  });
  await page.goto("/imports");
  const files = (names: string[]) =>
    names.map((name) => ({
      name,
      mimeType: "application/octet-stream",
      buffer: Buffer.from("fixture"),
    }));
  await page
    .getByLabel("选择录播视频")
    .setInputFiles(files(["录像10.mp4", "录像2.mp4"]));
  await page
    .getByLabel("选择弹幕文件")
    .setInputFiles(files(["录像2.xml", "录像10.mp4.xml"]));
  const queue = page.getByLabel("文件配对与上传队列");
  await expect(queue).toContainText("录像2.mp4 → 录像2.xml");
  await expect(queue).toContainText("录像10.mp4 → 录像10.mp4.xml");
  await page
    .getByRole("button", { name: "上传并开始分析", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "继续上传并分析", exact: true }),
  ).toBeVisible();
  await expect(queue).toContainText("已提交 1 段");
  await expect(page.getByLabel("选择录播视频")).toBeDisabled();
  const retry = page.getByLabel("选择弹幕文件");
  await expect(retry).toBeEnabled();
  await retry.setInputFiles(files(["错名.xml"]));
  await expect(
    page.getByText("请重新选择 录像10.mp4.xml", { exact: true }),
  ).toBeVisible();
  await retry.setInputFiles([
    { ...files(["录像10.mp4.xml"])[0], buffer: Buffer.from("corrected") },
  ]);
  await expect(retry).toHaveValue("");
  await page.evaluate(() => {
    history.pushState({}, "", "/rooms");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(
    page.getByRole("heading", { name: "直播间", exact: true }),
  ).toBeVisible();
  await page.evaluate(() => {
    history.pushState({}, "", "/imports");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(queue).toContainText("已提交 1 段");
  await page
    .getByRole("button", { name: "继续上传并分析", exact: true })
    .click();
  await expect(queue).toHaveCount(0);
  expect(submitted).toEqual(["录像2.mp4", "录像10.mp4"]);
  expect(commentBodies).toEqual(["fixture", "fixture", "corrected"]);
  expect(uploaded).toEqual([
    "录像2.mp4:video",
    "录像2.mp4:comments",
    "录像10.mp4:video",
    "录像10.mp4:comments",
    "录像10.mp4:comments",
  ]);
  expect(records.size).toBe(2);
  expect([...records.values()].map((record) => record.title)).toEqual([
    "录像2",
    "录像10",
  ]);
});

test("only deleting the resumed import unlocks its form, including after an upload failure", async ({
  page,
}) => {
  const records = ["saved", "other"].map((id) => ({
    id,
    title: id,
    video_name: id + ".mp4",
    sealed: false,
  }));
  let deny = true;
  await page.route("**/*", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/auth/status")
      return route.fulfill({ json: { enabled: false } });
    if (path === "/api/dashboard")
      return route.fulfill({ json: { rooms: [], counts: {} } });
    if (path === "/api/jobs") return route.fulfill({ json: { jobs: [] } });
    if (!path.startsWith("/api/recording-imports"))
      return path.startsWith("/api/") || path.startsWith("/auth/")
        ? route.fulfill({ json: [] })
        : route.continue();
    if (request.method() === "DELETE") {
      if (deny)
        return route.fulfill({ status: 409, json: { detail: "记录正在使用" } });
      records.splice(
        records.findIndex((item) => path.endsWith("/" + item.id)),
        1,
      );
      return route.fulfill({ json: { status: "deleted" } });
    }
    if (path.endsWith("/files/video"))
      return route.fulfill({ status: 503, json: { detail: "断开连接" } });
    return route.fulfill({ json: { imports: records } });
  });
  await page.goto("/imports");
  await expect(
    page.getByRole("button", { name: "继续上传", exact: true }),
  ).toHaveCount(2);
  await page
    .getByRole("button", { name: "继续上传", exact: true })
    .first()
    .click();
  const title = page.getByLabel("录播标题");
  const remove = page.getByRole("button", { name: "删除", exact: true });
  const confirm = page.getByRole("button", { name: "确认操作" });
  await expect(title).toBeDisabled();
  await remove.first().click();
  await confirm.click();
  await expect(page.getByRole("alertdialog").getByRole("alert")).toContainText(
    "记录正在使用",
  );
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(title).toHaveValue("saved");
  deny = false;
  await remove.last().click();
  await confirm.click();
  await expect(remove).toHaveCount(1);
  await expect(title).toBeDisabled();
  await page.getByLabel("选择录播视频").setInputFiles({
    name: "saved.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.from("test"),
  });
  await page.getByRole("button", { name: "继续上传并分析" }).click();
  await expect(
    page.getByRole("alert").filter({ hasText: "断开连接" }),
  ).toBeVisible();
  await remove.click();
  await confirm.click();
  await expect(title).toBeEnabled();
  await expect(title).toHaveValue("");
  await expect(page.getByLabel("文件配对与上传队列")).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "上传并开始分析" }),
  ).toBeEnabled();
});

test("a wrong resume filename can be corrected before the queue is frozen", async ({
  page,
}) => {
  const record = {
    id: "saved",
    title: "saved video",
    video_name: "saved.mp4",
    comments_name: null,
    video_uploaded: false,
    sealed: false,
  };
  let uploads = 0;
  await page.route("**/*", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith("/api/") && !path.startsWith("/auth/"))
      return route.continue();
    let data: unknown = [];
    if (path === "/auth/status") data = { enabled: false };
    if (path === "/api/dashboard") data = { rooms: [], counts: {} };
    if (path === "/api/jobs") data = { jobs: [] };
    if (path === "/api/recording-imports") data = { imports: [record] };
    if (path.endsWith("/files/video")) {
      uploads++;
      record.video_uploaded = true;
      data = record;
    }
    if (path.endsWith("/start")) {
      record.sealed = true;
      data = { job: {} };
    }
    await route.fulfill({ json: data });
  });
  await page.goto("/imports");
  await page.getByRole("button", { name: "继续上传", exact: true }).click();
  const input = page.getByLabel("选择录播视频");
  await input.setInputFiles({
    name: "wrong.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.from("video"),
  });
  await expect(
    page.getByText("请重新选择 saved.mp4", { exact: true }),
  ).toBeVisible();
  expect(uploads).toBe(0);
  await expect(input).toHaveValue("");
  await input.setInputFiles({
    name: "saved.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.from("video"),
  });
  await expect(input).toHaveValue("");
  await page
    .getByRole("button", { name: "继续上传并分析", exact: true })
    .click();
  await expect(page.getByLabel("文件配对与上传队列")).toHaveCount(0);
  await expect.poll(() => uploads).toBe(1);
});
