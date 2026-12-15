import { it, expect, expectTypeOf } from "vitest";
import {
  command,
  endpoint,
  type GetResponse,
  type ResponseOf,
} from "./command";

it("编码作业标识并拒绝非法路径参数", () => {
  expect(
    command("/api/jobs/{job_id}/retry", "post", { path: { job_id: "a/b ?" } }),
  ).toEqual({ path: "/api/jobs/a%2Fb%20%3F/retry", method: "POST" });
  expect(() =>
    command("/api/jobs/{job_id}/retry", "post", { path: { job_id: ".." } }),
  ).toThrow("编号");
  expect(() =>
    command("/api/rooms/{db_id}/stop", "post", { path: { db_id: 0 } }),
  ).toThrow("编号");
});

it("类型检查拒绝与服务端不一致的操作", () => {
  type Resume = Parameters<
    typeof command<"/api/rooms/{db_id}/resume", "post">
  >[2];
  type Schedule = Parameters<
    typeof command<"/api/schedules/{schedule_id}", "patch">
  >[2];
  type InvalidMethod = Parameters<
    typeof command<"/api/jobs/{job_id}/retry", "patch">
  >[2];
  type Stop = Parameters<typeof command<"/api/rooms/{db_id}/stop", "post">>[2];
  expectTypeOf<{ path: { db_id: number } }>().not.toExtend<Resume>();
  expectTypeOf<{
    path: { schedule_id: number };
    body: { enabled: boolean };
  }>().not.toExtend<Schedule>();
  expectTypeOf<InvalidMethod>().toBeNever();
  expectTypeOf<{ path: { room_id: number } }>().not.toExtend<Stop>();
  expectTypeOf<{
    path: { db_id: number };
    body: { produce: false };
  }>().toExtend<Resume>();
});

it("endpoint 支持全方法构造与强类型响应提取", () => {
  expect(endpoint("/api/settings/performance", "get")).toEqual({
    path: "/api/settings/performance",
    method: "GET",
  });
  expect(
    endpoint("/api/tasks", "get", {
      query: { status: "running", limit: 20 },
    }),
  ).toEqual({
    path: "/api/tasks?status=running&limit=20",
    method: "GET",
  });
  expect(
    endpoint("/api/rooms/{db_id}", "delete", { path: { db_id: 7 } }),
  ).toEqual({
    path: "/api/rooms/7",
    method: "DELETE",
  });

  type Perf = ResponseOf<"/api/settings/performance", "get">;
  type Dashboard = GetResponse<"/api/dashboard">;
  type TasksWithQuery = GetResponse<"/api/tasks?status=running">;

  expectTypeOf<Perf>().toExtend<{
    configured_profile: "eco" | "balanced" | "turbo" | "custom";
    effective_profile: "eco" | "balanced" | "turbo" | "custom";
    cpu_threads: number;
    gpu_duty_cycle_pct: number;
  }>();
  expectTypeOf<Dashboard>().toHaveProperty("stats");
  expectTypeOf<TasksWithQuery>().toExtend<{
    tasks: unknown[];
  }>();
});
