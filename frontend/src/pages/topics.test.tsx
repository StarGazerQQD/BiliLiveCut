import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { TopicsPage } from "./topics";

afterEach(() => vi.unstubAllGlobals());

async function openTopic(title: string, keywords: string[]) {
  const topic = {
    id: 3,
    title,
    summary: null,
    keywords,
    status: "active",
  };
  const fetcher = vi.fn(async (path: string, _init?: RequestInit) =>
    Response.json(
      path === "/auth/status"
        ? {
            enabled: true,
            authenticated: true,
            role: "admin",
            username: "admin",
          }
        : { topics: [topic] },
    ),
  );
  vi.stubGlobal("fetch", fetcher);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  await refreshAuth();
  const client = new QueryClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TopicsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "主题设置" }),
  );
  return { topic, fetcher, client, view };
}

it("changes the status without resubmitting long generated fields", async () => {
  const { fetcher, client, view } = await openTopic("题".repeat(244), [
    "词".repeat(81),
  ]);
  await userEvent.selectOptions(screen.getByLabelText("状态"), "confirmed");
  await userEvent.click(screen.getByRole("button", { name: "保存修改" }));
  await waitFor(() => {
    const request = fetcher.mock.calls.find(
      ([path]) => path === "/api/topics/3",
    )?.[1];
    expect(request?.method).toBe("PATCH");
    expect(JSON.parse(String(request?.body))).toEqual({ status: "confirmed" });
  });
  view.unmount();
  client.clear();
});

it("loads keyword arrays and does not submit a null summary as text", async () => {
  const { topic, fetcher, client, view } = await openTopic("主题", [
    "片头",
    "片尾",
  ]);
  expect(screen.getByLabelText("摘要")).toHaveValue("");
  expect(screen.getByLabelText("关键词 JSON 数组")).toHaveValue(
    JSON.stringify(topic.keywords),
  );
  const keywords = screen.getByLabelText("关键词 JSON 数组");
  await userEvent.clear(keywords);
  await userEvent.type(keywords, "123");
  await userEvent.click(screen.getByRole("button", { name: "保存修改" }));
  expect(await screen.findByText(/关键词须为/)).toBeInTheDocument();
  expect(fetcher.mock.calls.some(([path]) => path === "/api/topics/3")).toBe(
    false,
  );
  await userEvent.clear(keywords);
  await userEvent.click(keywords);
  await userEvent.paste(JSON.stringify(topic.keywords, null, 2));
  await userEvent.selectOptions(screen.getByLabelText("状态"), "blocked");
  await userEvent.click(screen.getByRole("button", { name: "保存修改" }));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.find(([path]) => path === "/api/topics/3"),
    ).toBeDefined(),
  );
  const request = fetcher.mock.calls.find(
    ([path]) => path === "/api/topics/3",
  )?.[1];
  const body = JSON.parse(String(request?.body));
  expect(request?.method).toBe("PATCH");
  expect(body.keywords_json).toBe(JSON.stringify(topic.keywords));
  expect(body.status).toBe("blocked");
  expect(body).not.toHaveProperty("summary");
  expect(body).not.toHaveProperty("keywords");
  view.unmount();
  client.clear();
});
