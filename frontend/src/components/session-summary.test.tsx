import { render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { SessionSummary } from "./session-summary";
import { OutputBody } from "./model-outputs";

it("explains a scheduled retry while retaining the adopted summary", () => {
  render(
    <SessionSummary
      value={{
        status: "pending",
        message: "等待重试，计划时间 09:30",
        summary: "上次采用的正文",
      }}
    />,
  );
  expect(screen.getByRole("status")).toHaveTextContent(
    "等待重试，计划时间 09:30",
  );
  expect(screen.getByText("上次采用的正文")).toBeInTheDocument();
});

it("explains a chapter policy change without hiding the verified result", () => {
  render(
    <SessionSummary
      value={{
        status: "ready",
        summary: "旧总结仍然有效",
        needs_regeneration: true,
        verification: { status: "verified" },
      }}
    />,
  );
  expect(screen.getByText("旧总结仍然有效")).toBeVisible();
  expect(screen.getByText(/手动重新生成.*可能产生模型费用/)).toBeVisible();
});

it("exports the verified chapter timeline separately from drafts", () => {
  render(
    <SessionSummary
      value={{
        status: "ready",
        summary: "全场",
        verification: { status: "verified" },
        chapter_timeline: "00:00:00 首章",
        chapters: [{ title: "首章", summary: "核验后的章节正文" }],
      }}
    />,
  );
  const disclosure = screen.getByText(/当前采用的小时章节/);
  expect(disclosure.closest("details")).not.toHaveAttribute("open");
  disclosure.click();
  expect(screen.getByText("核验后的章节正文")).toBeInTheDocument();
  expect(
    decodeURIComponent(
      screen
        .getByRole("link", { name: "导出章节时间轴" })
        .getAttribute("href") || "",
    ),
  ).toContain("00:00:00 首章");
});

it("keeps a failed verification draft readable without presenting it as verified", () => {
  render(
    <SessionSummary
      value={{
        status: "failed",
        summary: null,
        draft_summary: "完整的全场草稿正文",
        verification: {
          status: "failed",
          completed_nodes: 2,
          total_nodes: 3,
          error: "核验格式未通过",
        },
      }}
    />,
  );
  expect(screen.getByRole("article", { name: "总结草稿" })).toHaveTextContent(
    "完整的全场草稿正文",
  );
  expect(screen.getByRole("alert")).toHaveTextContent("核验格式未通过");
  expect(screen.queryByText("核验通过")).not.toBeInTheDocument();
  expect(screen.getByText("2 / 3 个节点")).toBeInTheDocument();
});

it("shows the final summary only after verification and renders model text safely", () => {
  const body = "<img src=x onerror=alert(1)>\n第二段原文";
  const { container } = render(
    <SessionSummary
      value={{
        status: "ready",
        summary: body,
        draft_summary: "旧草稿不应重复显示",
        verification: {
          status: "verified",
          completed_nodes: 1,
          total_nodes: 1,
        },
      }}
    />,
  );
  expect(screen.getByRole("article", { name: "已核验总结" })).toHaveTextContent(
    "<img src=x onerror=alert(1)>",
  );
  expect(container.querySelector("img")).toBeNull();
  expect(screen.queryByText("旧草稿不应重复显示")).not.toBeInTheDocument();
  expect(screen.getByText("核验通过")).toBeInTheDocument();
});

it("shows the adopted summary and marks only the affected passage of the new draft", () => {
  render(
    <SessionSummary
      value={{
        status: "failed",
        summary: "上一次采用的总结",
        draft_summary: "😀前文错误句结尾",
        verification: {
          status: "needs_review",
          issues: [
            {
              location: ["summary", "characters", 3, 6],
              reason: "原文没有这项说法",
              status: "needs_review",
            },
          ],
        },
      }}
    />,
  );
  expect(
    screen.getByRole("article", { name: "当前采用的总结" }),
  ).toHaveTextContent("上一次采用的总结");
  const draft = within(screen.getByRole("article", { name: "总结草稿" }));
  expect(draft.getByText("错误句")).toHaveTextContent("待复核");
  expect(draft.getByText("错误句")).toHaveTextContent("原文没有这项说法");
  expect(draft.getByText("😀前文")).not.toHaveTextContent("待复核");
  expect(draft.getByText("结尾")).not.toHaveTextContent("待复核");
});

it.each([
  ["recording", "录制结束后生成整场总结"],
  ["waiting", "等待转写与分析完成"],
  ["pending", "等待生成或继续处理"],
  ["unconfigured", "请在模型设置中启用整场总结路由，待处理请求会继续。"],
])("keeps %s separate from a generation failure", (status, label) => {
  render(<SessionSummary value={{ status }} />);
  expect(screen.getByRole("status")).toHaveTextContent(label);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("shows a generation failure without inventing a draft", () => {
  render(
    <SessionSummary value={{ status: "failed", error: "模型没有返回正文" }} />,
  );
  expect(screen.getByRole("alert")).toHaveTextContent("模型没有返回正文");
  expect(screen.queryByRole("article")).not.toBeInTheDocument();
});

it("keeps duplicate JSON fields intact when the complete response needs review", () => {
  const body = '{"title":"第一个标题","title":"第二个标题"}';
  render(
    <OutputBody
      body={body}
      issues={[
        { location: [], reason: "JSON 不允许重复字段", status: "needs_review" },
      ]}
    />,
  );
  expect(screen.getByText(body)).toBeVisible();
  expect(screen.getByRole("list", { name: "校验问题" })).toHaveTextContent(
    "全文待复核",
  );
  expect(screen.getByRole("list", { name: "校验问题" })).toHaveTextContent(
    "JSON 不允许重复字段",
  );
});

it("marks the only invalid field in a malformed summary and keeps its original reply", () => {
  render(
    <SessionSummary
      value={{
        status: "failed",
        draft_summary: '{"summary":123}',
        draft_parsed: false,
        verification: {
          status: "failed",
          issues: [
            {
              location: ["summary"],
              reason: "总结需要文本",
              status: "needs_review",
            },
          ],
        },
      }}
    />,
  );
  const draft = within(screen.getByRole("article", { name: "总结草稿" }));
  expect(draft.getByText("全文待复核")).toBeVisible();
  expect(draft.getByText("123").closest("dd")).toHaveTextContent(
    "总结需要文本",
  );
});

it("keeps a legacy ready summary readable without assuming verification", () => {
  render(
    <SessionSummary value={{ status: "ready", summary: "历史总结正文" }} />,
  );
  expect(screen.getByRole("article", { name: "总结正文" })).toHaveTextContent(
    "历史总结正文",
  );
  expect(screen.getByText("核验状态未知")).toBeInTheDocument();
  expect(screen.queryByText("核验通过")).not.toBeInTheDocument();
});

it("displays a rebuilt summary with its historical verification status", () => {
  render(
    <SessionSummary
      value={{ status: "archived", summary: "从原库读取的总结" }}
    />,
  );
  expect(
    screen.getByRole("article", { name: "历史总结正文" }),
  ).toHaveTextContent("从原库读取的总结");
  expect(screen.getByText("重建后未重新核验")).toBeInTheDocument();
  expect(screen.queryByText("核验通过")).not.toBeInTheDocument();
});
