import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  acceptedJobId,
  allowsAutomaticRefresh,
  useAction,
  useApi,
  type Schemas,
} from "@/api/client";
import { Button } from "@/components/ui/button";
import { obj } from "@/lib/data";

export function useBackgroundJob(path: string, label: string) {
  const client = useQueryClient();
  const action = useAction();
  const response = action.variables?.path === path ? action.data : undefined;
  const id = acceptedJobId(response);
  const [settled, setSettled] = useState<unknown>();
  const job = useApi<Schemas["WebJobItem"]>(
    id ? `/api/jobs/${encodeURIComponent(id)}` : "/api/jobs",
    2000,
    Boolean(id) && settled !== response,
  );
  const status = id ? job.data?.status : undefined;
  const done =
    status === "succeeded" || status === "cancelled" || status === "failed";
  useEffect(() => {
    if (done && settled !== response) {
      setSettled(response);
      void client.invalidateQueries({
        queryKey: ["api"],
        predicate: ({ queryKey }) =>
          !String(queryKey[1]).startsWith("/api/jobs/"),
      });
    }
  }, [client, done, response, settled]);
  const waiting = Boolean(id) && !done;
  const busy =
    action.isPending ||
    (waiting && (job.isFetching || allowsAutomaticRefresh(job.error)));
  const feedback =
    waiting && job.error ? (
      <div role="alert">
        {label}状态读取失败，作业可能仍在执行。{job.error.message}
        <Button
          variant="outline"
          disabled={job.isFetching}
          onClick={() => void job.refetch()}
        >
          重新读取状态
        </Button>
      </div>
    ) : id ? (
      <span role={status === "failed" ? "alert" : "status"}>
        {label}
        {status === "succeeded"
          ? "已完成"
          : status === "failed"
            ? `失败，${job.data?.error || "请查看任务详情"}`
            : status === "cancelled"
              ? "已取消"
              : "已受理，等待执行结果"}
      </span>
    ) : obj(response).status === "accepted" ? (
      <span role="alert">已受理但缺少作业编号，请在任务页查看进度。</span>
    ) : null;
  return {
    busy,
    feedback,
    progress: waiting ? job.data?.progress : undefined,
    message: waiting ? job.data?.message : undefined,
    result: id
      ? status === "succeeded"
        ? job.data?.result
        : undefined
      : obj(response).status !== "accepted"
        ? response
        : undefined,
    submit: (body?: unknown) => action.mutateAsync({ path, body }),
  };
}
