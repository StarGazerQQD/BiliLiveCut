import { it, expect, expectTypeOf } from "vitest";
import { command } from "./command";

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
