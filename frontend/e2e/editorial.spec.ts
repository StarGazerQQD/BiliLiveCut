import { test, expect, type Page } from "@playwright/test";
import type { components } from "../src/api/schema.js";

const view = {
  schema_version: "editorial-view-v1",
  title: "主播解释比赛规则",
  summary: "每轮计分和胜负说明",
  explanation_state: "available",
  editorial_state: "not_run",
  evidence: [],
  hotspot_event_id: 81,
  candidate_id: 22,
  event_id: 17,
  technical_score: null,
};

async function basicRoutes(page: Page, editorial: object = view) {
  await page.route("**/*", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!/^\/(api|auth|review\/api)/.test(path)) return route.continue();
    if (path === "/auth/status")
      return route.fulfill({ json: { enabled: false } });
    if (path === "/api/dashboard")
      return route.fulfill({ json: { rooms: [], counts: {} } });
    if (path === "/api/events") return route.fulfill({ status: 204 });
    if (path === "/api/jobs") return route.fulfill({ json: { jobs: [] } });
    if (path === "/api/sessions/7/timeline")
      return route.fulfill({
        json: {
          session: { session_id: 7, title: "测试场次", status: "stopped" },
          counts: { visible: 1, rejected: 0 },
          points: [
            {
              key: "hotspot:81",
              point_type: "hotspot",
              hotspot_event_id: 81,
              candidate_id: 22,
              event_id: 17,
              title: view.title,
              summary: view.summary,
              hotspot_duration_s: 20,
              clip_duration_s: 6,
              review_url: "/review/22",
              editorial,
            },
          ],
        },
      });
    if (path === "/review/api/22")
      return route.fulfill({
        json: {
          candidate: {
            id: 22,
            session_id: 7,
            start_ts: "2026-10-26T10:00:00",
            end_ts: "2026-10-26T10:00:06",
          },
          viewer: { actor: "本机管理员", role: "admin", blinded: false },
          editorial,
          workflow: {
            claim: { active: true, claimed_by: "本机管理员" },
            draft: { reason: "服务端备注" },
          },
        },
      });
    return route.fulfill({ json: [] });
  });
}

test("刷新后保留当前采用的解释、待复核引文、无正文原因和先前尝试", async ({
  page,
}) => {
  await basicRoutes(page, { ...view, explanation_operation_id: "adopted" });
  const receipts = [
    {
      kind: "hotspot",
      target_id: 81,
      number: 2,
      stage: "grounding",
      operation_id: "partial",
      created_at: "2026-01-01T10:00:00Z",
      phase: "final",
      status: "needs_review",
      body: JSON.stringify({
        judgements: [{ quotes: ["已核实的引文", "找不到来源的引文"] }],
      }),
      issues: [
        {
          location: ["judgements", 0, "quotes", 1],
          reason: "这条引文无法在原文定位",
          status: "needs_review",
        },
      ],
    },
    {
      kind: "hotspot",
      target_id: 81,
      number: 1,
      stage: "explanation",
      operation_id: "empty",
      created_at: "2026-01-01T09:00:00Z",
      phase: "final",
      status: "no_body",
      body: null,
      issues: [
        { location: [], reason: "服务未返回内容", status: "needs_review" },
      ],
    },
    {
      kind: "hotspot",
      target_id: 81,
      number: 1,
      stage: "explanation",
      operation_id: "partial",
      created_at: "2026-01-01T08:00:00Z",
      phase: "prior_attempt",
      status: "needs_review",
      body: "{坏 JSON 的可读片段",
      issues: [
        { location: [], reason: "无法解析 JSON", status: "needs_review" },
      ],
    },
    {
      kind: "hotspot",
      target_id: 81,
      number: 2,
      stage: "explanation",
      operation_id: "adopted",
      created_at: "2026-01-01T07:00:00Z",
      phase: "final",
      status: "validated",
      body: JSON.stringify({ title: "已采用版本的标题" }),
      issues: [
        { location: ["title"], reason: "首次缺少标题", status: "resolved" },
      ],
    },
  ];
  await page.route("**/model-outputs?**", (route) =>
    route.fulfill({ json: receipts }),
  );
  await page.goto("/sessions?session=7");
  for (const reload of [false, true]) {
    if (reload) await page.reload();
    const point = page
      .getByRole("article")
      .filter({ has: page.getByRole("heading", { name: "主播解释比赛规则" }) })
      .first();
    await expect(
      point.getByText("每轮计分和胜负说明", { exact: true }),
    ).toBeVisible();
    await point.getByText("校验问题与本次输出", { exact: true }).click();
    const cited = point
      .locator("dd")
      .filter({ has: page.getByText("找不到来源的引文", { exact: true }) })
      .last();
    await expect(cited.getByText(/这条引文无法在原文定位/)).toBeVisible();
    const supported = point
      .locator("dd")
      .filter({ has: page.getByText("已核实的引文", { exact: true }) })
      .last();
    await expect(supported.getByText("待复核", { exact: true })).toHaveCount(0);
    await expect(point.getByText(/本次未生成正文/)).toBeVisible();
    await expect(point.getByText(/服务未返回内容/)).toBeVisible();
    await expect(
      point.getByText("{坏 JSON 的可读片段", { exact: true }),
    ).toBeVisible();
    await expect(point.getByText(/先前尝试/)).toBeVisible();
    await expect(
      point.getByText("重试后已通过", { exact: true }),
    ).toBeVisible();
    await expect(
      point.getByText("当前采用的解释", { exact: true }),
    ).toBeVisible();
  }
});

test("invalid interaction link does not issue a detail request", async ({
  page,
}) => {
  await basicRoutes(page);
  const details: string[] = [];
  page.on("request", (request) => {
    if (
      new URL(request.url()).pathname.startsWith(
        "/api/sessions/7/interactions/",
      )
    )
      details.push(request.url());
  });
  await page.goto("/sessions?session=7&interaction=invalid%2Fitem%3Fother");
  await expect(page.getByText("互动编号无效，请重新选择互动。")).toBeVisible();
  expect(details).toEqual([]);
});

test("历史检索返回场次后保留筛选条件", async ({ page }) => {
  await basicRoutes(page);
  const eid = "c".repeat(64);
  const hit = {
    session_id: 7,
    record: {
      event: {
        id: eid,
        kind: "speech",
        text: "春日演唱",
        source: "transcript",
      },
    },
  };
  await page.route("**/api/history/sessions", (r) =>
    r.fulfill({
      json: [
        {
          session_id: 7,
          platform: "local",
          creator: null,
          name: "测试主播",
          indexed: true,
        },
      ],
    }),
  );
  await page.route("**/api/history/search?**", (r) =>
    r.fulfill({
      json: {
        items: [{ hit, sessions: [7], location: null }],
        total: 1,
        indexed_sessions: 1,
        pending_sessions: 0,
      },
    }),
  );
  await page.route("**/api/sessions/7/interactions/" + eid, (r) =>
    r.fulfill({ json: { selected: { hit, location: null }, links: [] } }),
  );
  await page.route("**/api/sessions/7/interactions?**", (r) =>
    r.fulfill({ json: { items: [], total: 0 } }),
  );
  await page.goto("/sessions");
  await page.getByText("跨场次历史检索", { exact: true }).click();
  await page.getByLabel("关键词、观众昵称或编号").fill("春日");
  await page.getByRole("button", { name: "搜索历史" }).click();
  await page.getByRole("link", { name: "查看场次 #7 的互动" }).click();
  await expect(page).toHaveURL(new RegExp("interaction=" + eid));
  await page.getByRole("button", { name: "返回全部场次" }).click();
  await expect(page.getByLabel("关键词、观众昵称或编号")).toHaveValue("春日");
});

test("章节冲突保留草稿和原片微秒边界", async ({ page }) => {
  await basicRoutes(page);
  const chapter = {
    title: "开场",
    start: "2026-01-01T00:00:00.000123Z",
    end: "2026-01-01T00:00:04Z",
    evidence: null,
  };
  let revision = 1;
  let title = chapter.title;
  const saves: unknown[] = [];
  await page.route("**/api/sessions/7/chapters", async (r) => {
    if (r.request().method() === "PUT") {
      const body = r.request().postDataJSON();
      saves.push(body);
      if (revision === 1) {
        revision = 2;
        title = "另一位编辑修改";
        return r.fulfill({ status: 409, json: { detail: "章节已变化" } });
      }
      revision++;
      title = body.chapters[0].title;
    }
    return r.fulfill({
      json: {
        edition: { revision, actor: "编辑", chapters: [{ ...chapter, title }] },
        locations: [{}],
        basis: String(revision),
        origin: 0,
      },
    });
  });
  await page.goto("/sessions?session=7");
  await page.getByText("场次章节", { exact: true }).click();
  await page.getByRole("button", { name: "编辑章节" }).click();
  await page.getByLabel("标题", { exact: true }).fill("我的标题");
  await page.getByRole("button", { name: "保存章节" }).click();
  await expect(page.getByText("另一位编辑修改", { exact: true })).toBeVisible();
  await expect(page.getByLabel("标题", { exact: true })).toHaveValue(
    "我的标题",
  );
  await page.getByRole("button", { name: "已核对，保留我的草稿" }).click();
  await page.getByRole("button", { name: "保存章节" }).click();
  await expect(page.getByText("我的标题", { exact: true })).toBeVisible();
  expect(saves).toEqual(
    ["1", "2"].map((expected) => ({
      expected,
      chapters: [{ ...chapter, title: "我的标题" }],
    })),
  );
});

test("从明确的历史版本恢复并保留新版本编号", async ({ page }) => {
  await basicRoutes(page);
  const group = "a".repeat(64);
  const restored: unknown[] = [];
  const v = {
    group,
    revision: 1,
    latest: 1,
    before_verifiable: true,
    actor: "编辑",
    at: "2026-01-01T00:00:00Z",
    segment: 3,
    peak: "2026-01-01T00:00:03Z",
    before: { status: "pending", reason: "原始判断" },
    after: { status: "rejected", reason: "重评结果" },
    restored: null,
  };
  await page.route("**/editorial-reanalysis/versions?**", (r) =>
    r.fulfill({
      json: restored.length
        ? [
            { ...v, revision: 2, latest: 2, restored: 1 },
            { ...v, latest: 2 },
          ]
        : [v],
    }),
  );
  await page.route("**/versions/" + group + "/restore", (r) => {
    restored.push(r.request().postDataJSON());
    return r.fulfill({ json: { revision: 2 } });
  });
  await page.goto("/sessions?session=7");
  await page.getByText("比较与恢复重评版本", { exact: true }).click();
  await expect(page.getByText("原始判断", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "采用变更前结果" }).click();
  await page.getByRole("button", { name: "确认操作", exact: true }).click();
  await expect(page.getByRole("heading", { name: /版本 2/ })).toBeVisible();
  expect(restored).toEqual([{ revision: 1, side: "before", expected: 1 }]);
});

for (const url of ["/sessions?session=7", "/review/22"]) {
  test(`collapses independent understanding by default on ${url}`, async ({
    page,
  }) => {
    await basicRoutes(page, {
      ...view,
      clip_standalone: null,
      clip_boundary_status: "uncertain",
      execution: {
        elapsed_s: 1,
        attempts: [],
        result: {
          verdict: "recommend",
          interest_rating: 3,
          hook: "规则说明",
          reason: "讲清比赛规则",
          standalone: true,
          boundary_status: "complete",
          uncertainties: [],
          evidence_ids: [],
        },
      },
    });
    await page.goto(url);
    const model = page.getByText(/模型判断范围内独立理解：可以/);
    const clip = page.getByText(/实际成片独立理解：尚未确认/);
    const toggle = page.getByText("独立理解与成片边界");
    await expect(model).toBeHidden();
    await expect(clip).toBeHidden();
    await toggle.click();
    await expect(model).toBeVisible();
    await expect(clip).toBeVisible();
    await toggle.focus();
    await page.keyboard.press("Enter");
    await expect(model).toBeHidden();
    await page.keyboard.press("Space");
    await expect(clip).toBeVisible();
  });
}

test("keeps a reviewer's source coordinates separate from the candidate preview", async ({
  page,
}) => {
  await basicRoutes(page);
  await page.route("**/review/api/22", (route) =>
    route.fulfill({
      json: {
        candidate: { id: 22, session_id: 7 },
        viewer: { actor: "审核员", role: "reviewer", blinded: true },
        media_url: "/review/api/22/preview",
        source_location: {
          session_id: 7,
          status: "located",
          time_basis: "candidate_window",
          spans: [
            {
              status: "located",
              file_name: "part.ts",
              segment_id: 71,
              source_start_s: 25.5,
              source_end_s: 30,
              media_url: null,
            },
          ],
        },
      },
    }),
  );
  await page.goto("/review/22");
  const preview = page.locator('video[src="/review/api/22/preview"]');
  await expect(preview).toHaveCount(1);
  await page.getByRole("button", { name: "原片定位" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText(/文件内 25.5–30 秒/)).toBeVisible();
  await expect(dialog.getByText(/当前审核权限/)).toBeVisible();
  await expect(dialog.locator("video")).toHaveCount(0);
  await expect(preview).toHaveJSProperty("currentTime", 0);
});

test("知识库链接按已提交的范围、时间和页码恢复，清空后不沿用旧场次", async ({
  page,
}) => {
  await basicRoutes(page);
  const searches: URLSearchParams[] = [];
  await page.route("**/api/knowledge?**", (route) => {
    searches.push(new URL(route.request().url()).searchParams);
    return route.fulfill({ json: { total: 51, items: [] } });
  });
  await page.route("**/api/knowledge/accumulation", (route) =>
    route.fulfill({ json: { enabled: false } }),
  );
  await page.goto(
    "/knowledge?scope=session&session_id=7&offset=100&limit=1&entry=bad",
  );
  await expect(page.getByLabel("参考场次编号")).toHaveValue("7");
  await page.getByLabel("检索范围").selectOption("room");
  await page.getByLabel("参考场次编号").fill("17");
  await page.getByLabel("搜索知识").fill("赛制");
  await page.getByLabel("有效时点").fill("2026-01-02T10:22");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page).toHaveURL(/page=2/);
  const address = new URL(page.url());
  expect(address.searchParams.get("scope")).toBe("room");
  expect(address.searchParams.get("session_id")).toBe("17");
  expect(address.searchParams.get("q")).toBe("赛制");
  await page.goto("/knowledge");
  await page.goto(address.href);
  await expect(page.getByLabel("检索范围")).toHaveValue("room");
  await expect(page.getByLabel("参考场次编号")).toHaveValue("17");
  await expect(page.getByLabel("有效时点")).toHaveValue(/^2026-01-02T10:22/);
  await expect(page.getByRole("button", { name: "上一页" })).toBeEnabled();
  expect(searches.at(-1)?.get("offset")).toBe("25");
  expect(searches.at(-1)?.get("session_id")).toBe("17");
  for (const params of searches) {
    expect(params.getAll("limit")).toEqual(["25"]);
    expect(params.getAll("offset")).toHaveLength(1);
    expect(params.has("entry") || params.has("page")).toBe(false);
  }
  await page.getByLabel("检索范围").selectOption("");
  await page.getByLabel("搜索知识").clear();
  await page.getByLabel("有效时点").clear();
  await page.getByRole("button", { name: "查询", exact: true }).click();
  await expect(page).toHaveURL(/\/knowledge$/);
  await expect(page.getByRole("button", { name: "上一页" })).toBeDisabled();
});

test("从本场知识纠正进入重评、候选草稿和导出，再返回原记录", async ({
  page,
}) => {
  await basicRoutes(page);
  const entry = "a".repeat(32);
  const version = {
    entry,
    sequence: 1,
    origin: "manual",
    decision: "confirmed",
    action: "confirm",
    scope: { kind: "session", label: "场次 7" },
    statement: {
      category: "knowledge",
      form: "definition",
      topic: "赛制依据",
      body: "初步解释",
    },
  };
  await page.route("**/api/knowledge?**", (route) => {
    const params = new URL(route.request().url()).searchParams;
    expect(params.get("session_id")).toBe("7");
    expect(params.get("current_only")).toBe("true");
    return route.fulfill({ json: { total: 1, items: [version] } });
  });
  await page.route("**/api/knowledge/accumulation", (route) =>
    route.fulfill({ json: { enabled: false } }),
  );
  await page.route("**/api/knowledge/" + entry, async (route) => {
    if (route.request().method() === "PATCH") {
      const patch = route.request().postDataJSON();
      expect(patch.expected).toBe(1);
      version.statement.body = patch.correction.body;
      version.sequence++;
      version.action = "correct";
      return route.fulfill({ json: version });
    }
    return route.fulfill({
      json: {
        history: [version],
        conflicts: [],
        sources: [
          {
            state: "located",
            evidence: { kind: "chat", root: "demo/chat/71" },
            local: { kind: "chat", session_id: 7, row_id: 71 },
          },
        ],
      },
    });
  });
  type Cut = components["schemas"]["CutRange"];
  let draft: { revision: number; ranges: Cut[] } = { revision: 0, ranges: [] };
  let downloaded = false;
  await page.route("**/api/sessions/7/chapters", (r) =>
    r.fulfill({
      json: {
        basis: "demo",
        edition: { revision: 0, chapters: [] },
        locations: [],
      },
    }),
  );
  await page.route("**/api/history/sessions", (r) =>
    r.fulfill({ json: [{ session_id: 7, name: "本场" }] }),
  );
  await page.route("**/api/sessions/7/narrative**", async (r) => {
    const url = new URL(r.request().url());
    expect(url.searchParams.get("candidate")).toBe("22");
    if (url.pathname.endsWith("/project")) {
      expect(url.searchParams.get("revision")).toBe("1");
      downloaded = true;
      return r.fulfill({ contentType: "application/zip", body: "PK" });
    }
    if (r.request().method() === "PUT") {
      const submitted = r.request().postDataJSON();
      expect(submitted.revision).toBe(0);
      expect(submitted.ranges).toHaveLength(1);
      expect(submitted.ranges[0]).toMatchObject({
        session_id: 7,
        label: "赛制说明",
        start_us: 1000000,
        end_us: 2000000,
      });
      draft = { revision: 1, ranges: submitted.ranges };
    }
    return r.fulfill({
      json: {
        draft,
        fps: 30,
        frames: draft.ranges.length * 30,
        cues: [],
        unindexed_sessions: [],
        pieces: draft.ranges.map(() => ({
          item: 0,
          session_id: 7,
          segment_id: 71,
          sequence_in: 0,
          sequence_out: 30,
          source_in: 30,
          source_out: 60,
          status: "located",
          media_url: "/api/sessions/7/segments/71/source",
        })),
      },
    });
  });
  const submissions: unknown[] = [];
  const selections: { keys: string[] }[] = [];
  await page.route(
    /\/api\/sessions\/7\/editorial-reanalysis(?:\/preview)?$/,
    async (route) => {
      const request = route.request();
      const selection = request.postDataJSON();
      if (new URL(request.url()).pathname.endsWith("/preview")) {
        selections.push(selection);
        const keys = selection.keys.length
          ? selection.keys
          : ["hotspot:81", "hotspot:82", "hotspot:83"];
        return route.fulfill({
          json: {
            session_id: 7,
            total: keys.length,
            next_offset: null,
            fingerprint: "a".repeat(64),
            targets: keys.map((key: string) => ({
              key,
              verdict: "unknown",
              protection: key === "hotspot:83" ? "human_decision" : null,
            })),
          },
        });
      }
      submissions.push(selection);
      return route.fulfill({
        status: 202,
        json: {
          job_id: "editorial-job",
          status: "queued",
          status_url: "/api/jobs/editorial-job",
        },
      });
    },
  );
  await page.route("**/api/jobs/editorial-job", (route) =>
    route.fulfill({
      json: {
        id: "editorial-job",
        status: "succeeded",
        message: "重新分析完成",
        result: {
          updated: 1,
          skipped: 0,
          targets: [{ key: "hotspot:81", status: "updated" }],
        },
      },
    }),
  );
  await page.goto("/sessions?session=7");
  await page.getByRole("link", { name: "本场知识" }).click();
  await page.getByLabel("搜索知识").fill("赛制");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  await page.getByRole("button", { name: /赛制依据.*初步解释/ }).click();
  await expect(page).toHaveURL(new RegExp("entry=" + entry));
  await page.reload();
  await expect(page.getByLabel("搜索知识")).toHaveValue("赛制");
  await page.getByRole("button", { name: "纠正内容" }).click();
  await page.getByLabel("修订内容").fill("已核对比赛规则");
  await page.getByRole("button", { name: "保存纠正" }).click();
  await expect(
    page.getByText("已核对比赛规则", { exact: true }).first(),
  ).toBeVisible();
  await page.getByRole("link", { name: "查看来源场次并重评" }).click();
  await expect(page).toHaveURL(/session=7#editorial-reanalysis$/);
  await expect(page.getByText(/热点跨度 00:20/)).toBeVisible();
  await expect(page.getByText(/实际成片 00:06/)).toBeVisible();
  expect(submissions).toHaveLength(0);
  expect(selections).toHaveLength(0);
  await page.getByRole("button", { name: "预览分析对象" }).click();
  await expect(page.getByLabel("选择 hotspot:83")).toBeDisabled();
  await page.getByLabel("选择 hotspot:82").uncheck();
  await expect(
    page.getByRole("button", { name: "确认重新分析" }),
  ).toBeDisabled();
  await page.getByRole("button", { name: "更新所选对象预览" }).click();
  await expect(
    page.getByRole("button", { name: "确认重新分析" }),
  ).toBeEnabled();
  await page.getByRole("button", { name: "确认重新分析" }).click();
  expect(submissions).toHaveLength(0);
  await page.getByRole("button", { name: "确认操作", exact: true }).click();
  await expect(page.getByText("已更新 1 项，跳过 0 项")).toBeVisible();
  expect(submissions).toEqual([
    {
      selection: {
        session_id: 7,
        keys: ["hotspot:81"],
        verdicts: [],
        failed_only: false,
        offset: 0,
        limit: 50,
      },
      fingerprint: "a".repeat(64),
    },
  ]);
  expect(selections).toHaveLength(2);
  await page.getByRole("link", { name: "打开审片" }).click();
  await page.getByRole("link", { name: "打开候选多段剪辑草稿" }).click();
  await expect(page).toHaveURL(/session=7&candidate=22$/);
  await page.getByLabel("片段名称", { exact: true }).fill("赛制说明");
  await page.getByLabel("入点（场次秒）").fill("1");
  await page.getByLabel("出点（场次秒）").fill("2");
  await page.getByRole("button", { name: "加入草稿" }).click();
  await page.getByRole("button", { name: "保存多段草稿" }).click();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 Shotcut 工程" }).click();
  expect((await download).suggestedFilename()).toBe("session-7-edit.zip");
  expect(downloaded).toBe(true);
  for (const name of ["返回候选审片", "返回场次时间线", "返回知识记录"])
    await page.getByRole("button", { name, exact: true }).click();
  await expect(page.getByLabel("搜索知识")).toHaveValue("赛制");
  await expect(page.getByRole("heading", { name: "赛制依据" })).toBeVisible();
  await expect(
    page.getByLabel("自动积累后续分段摘要（待确认）"),
  ).not.toBeChecked();
});

test("refresh restores editorial HTTP state without overwriting unsaved review notes", async ({
  page,
}) => {
  await basicRoutes(page);
  let release: (() => void) | undefined;
  const ready = new Promise<void>((resolve) => {
    release = resolve;
  });
  let streams = 0;
  let reads = 0;
  let changed = false;
  let writes = 0;
  await page.route("**/api/events", async (route) => {
    if (++streams > 1) return route.fulfill({ status: 204 });
    await ready;
    return route.fulfill({
      contentType: "text/event-stream",
      body: `id: ${"b".repeat(32)}:1\nevent: invalidate\ndata: {"version":1,"topics":["state"]}\n\n`,
    });
  });
  await page.route("**/review/api/22", (route) => {
    if (route.request().method() !== "GET") writes++;
    reads++;
    return route.fulfill({
      json: {
        candidate: {
          id: 22,
          start_ts: "2026-10-26T10:00:00",
          end_ts: "2026-10-26T10:00:06",
        },
        viewer: { actor: "本机管理员", role: "admin", blinded: false },
        editorial: {
          ...view,
          summary: changed ? "更新后的解释" : view.summary,
        },
        workflow: {
          claim: { active: true, claimed_by: "本机管理员" },
          draft: { reason: changed ? "新服务端备注" : "旧服务端备注" },
        },
      },
    });
  });
  try {
    await page.goto("/review/22");
    await expect(page.getByRole("heading", { name: view.title })).toBeVisible();
    await page.getByLabel("审核备注", { exact: false }).fill("我的未提交判断");
    await expect.poll(() => streams).toBe(1);
    const before = reads;
    changed = true;
    release?.();
    await expect.poll(() => reads, { timeout: 2500 }).toBeGreaterThan(before);
    await expect(page.getByText("更新后的解释")).toBeVisible();
    await expect(page.getByLabel("审核备注", { exact: false })).toHaveValue(
      "我的未提交判断",
    );
    expect(writes).toBe(0);
  } finally {
    release?.();
  }
});
