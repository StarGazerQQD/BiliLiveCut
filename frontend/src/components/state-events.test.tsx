import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { refreshAuth } from "@/api/auth";
import { StateEvents } from "./state-events";

afterEach(() => vi.unstubAllGlobals());

it("merges event scopes without refreshing unrelated settings and resyncs the same cursor", async () => {
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      stream = controller;
    },
  });
  const notify = (kind: string, id: number, topics: string[]) => {
    const data = JSON.stringify({ version: 1, topics });
    stream.enqueue(
      new TextEncoder().encode(
        `id: ${"b".repeat(32)}:${id}\nevent: ${kind}\ndata: ${data}\n\n`,
      ),
    );
  };
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/auth/status")
      return Response.json({
        enabled: true,
        authenticated: true,
        username: "admin",
        role: "admin",
      });
    expect(path).toBe("/api/events");
    return new Response(body, {
      headers: { "Content-Type": "text/event-stream" },
    });
  });
  await refreshAuth();
  const client = new QueryClient();
  const jobs = [
    "/api/jobs?limit=5",
    "/api/jobs/42",
    "/api/recording-imports/42",
  ];
  const review = [
    "/review/api/queue?mine=true",
    "/review/api/9/model-outputs",
    "/review/api/9/waveform",
    "/collection/api/9",
    "/api/candidates/9",
  ];
  const settings = [
    "/api/settings/configuration",
    "/api/jobs-other",
    "/api/rooms",
  ];
  const paths = [...jobs, ...review, ...settings];
  const reset = () =>
    paths.forEach((path) => client.setQueryData(["api", path], 1));
  const invalidated = () =>
    paths.filter((path) => client.getQueryState(["api", path])?.isInvalidated);
  reset();
  const view = render(
    <QueryClientProvider client={client}>
      <StateEvents />
    </QueryClientProvider>,
  );
  try {
    notify("invalidate", 1, ["jobs"]);
    await waitFor(() => expect(invalidated()).toEqual(jobs));
    reset();
    notify("invalidate", 2, ["review"]);
    notify("invalidate", 3, ["jobs"]);
    await waitFor(() => expect(invalidated()).toEqual([...jobs, ...review]));
    reset();
    const unrelated = ["api", "/review/api-other/9"];
    client.setQueryData(unrelated, 1);
    notify("invalidate", 4, ["state"]);
    await waitFor(() => expect(invalidated()).toEqual(paths));
    expect(client.getQueryState(unrelated)?.isInvalidated).toBe(false);
    reset();
    notify("invalidate", 5, ["jobs"]);
    notify("resync", 5, []);
    await waitFor(() => expect(invalidated()).toEqual(paths));
  } finally {
    view.unmount();
    stream.close();
    client.clear();
  }
});
