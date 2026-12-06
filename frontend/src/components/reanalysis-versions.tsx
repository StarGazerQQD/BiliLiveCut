import { useState } from "react";
import { useAction, useApi, type Schemas } from "@/api/client";
import { Button } from "@/components/ui/button";
import { ConfirmButton, QueryState } from "@/components/workbench";
import { time } from "@/lib/data";

function Result({ data }: { data: Schemas["ComparedResult"] }) {
  return (
    <div className="space-y-1 text-sm">
      <p>
        {data.verdict || data.status || "未入选"}
        {data.score != null && ` · 评分 ${data.score}`}
      </p>
      {data.start && data.end && (
        <p>
          {time(data.start)} – {time(data.end)}
        </p>
      )}
      {data.reason && <p>{data.reason}</p>}
    </div>
  );
}

export function ReanalysisVersions({ sid }: { sid: number }) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const path = `/api/sessions/${sid}/editorial-reanalysis/versions`;
  const query = useApi<Schemas["EditionView"][]>(
    path + "?limit=30&offset=" + offset,
    15000,
    open,
  );
  const action = useAction();
  return (
    <details
      className="space-y-3 rounded-2xl border bg-card p-5"
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="cursor-pointer font-medium">
        比较与恢复重评版本
      </summary>
      {open && (
        <QueryState query={query}>
          {!query.data?.length && <p>本页没有重评记录。</p>}
          {query.data?.map((v) => (
            <article
              key={v.group + v.revision}
              className="space-y-2 rounded-lg border p-3"
            >
              <h3>
                原始分段 #{v.segment} · 峰值 {time(v.peak)} · 版本 {v.revision}
              </h3>
              <p className="text-sm">
                {time(v.at)} · {v.actor}
                {v.restored != null && ` · 从版本 ${v.restored} 恢复`}
              </p>
              <div className="grid gap-3 sm:grid-cols-2">
                {(["before", "after"] as const).map((side) => (
                  <div key={side}>
                    <strong>{side === "before" ? "变更前" : "变更后"}</strong>
                    <Result data={v[side]} />
                    {side === "before" && !v.before_verifiable && (
                      <p className="text-sm">
                        此历史判断缺少可核对的原片依据。
                      </p>
                    )}
                    <ConfirmButton
                      title={`采用版本 ${v.revision} ${side === "before" ? "变更前" : "变更后"}的结果？`}
                      description="采用后会新增一条恢复记录。已有人工审批或原片依据发生变化时，系统会保留当前判断。"
                      disabled={
                        action.isPending ||
                        (side === "before" && !v.before_verifiable) ||
                        (side === "after" && v.revision === v.latest)
                      }
                      onConfirm={async () => {
                        await action.mutateAsync({
                          path: path + "/" + v.group + "/restore",
                          body: {
                            revision: v.revision,
                            expected: v.latest,
                            side,
                          },
                          success: "已恢复所选判断",
                        });
                      }}
                    >
                      {side === "before" ? "采用变更前结果" : "采用变更后结果"}
                    </ConfirmButton>
                  </div>
                ))}
              </div>
            </article>
          ))}
          {action.error && <p role="alert">{action.error.message}</p>}
          {(offset > 0 || query.data?.length === 30) && (
            <div>
              <Button
                variant="ghost"
                disabled={!offset}
                onClick={() => setOffset(offset - 30)}
              >
                上一页
              </Button>
              <Button
                variant="ghost"
                disabled={query.data?.length !== 30}
                onClick={() => setOffset(offset + 30)}
              >
                下一页
              </Button>
            </div>
          )}
        </QueryState>
      )}
    </details>
  );
}
