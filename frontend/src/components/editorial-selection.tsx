import { useState } from "react";
import type { FormEvent } from "react";
import { useAction, useApi } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

export function operationId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

export function EditorialSelection({ session }: { session: number }) {
  const [kind, setKind] = useState("add");
  const [operation, setOperation] = useState(operationId);
  const [created, setCreated] = useState<number[]>([]);
  const base = `/api/sessions/${session}`;
  const sample = useApi<"tuning" | "holdout" | null>(
    base + "/editorial-sample",
    false,
  );
  const action = useAction();
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const parents = String(data.get("parents") || "")
      .trim()
      .split(/[\s,，]+/)
      .filter(Boolean)
      .map(Number);
    action.mutate(
      {
        path: base + "/editorial-selections",
        body: {
          operation_id: operation,
          action: kind,
          reason: data.get("reason"),
          goal: data.get("goal") || null,
          parents,
          ...(kind === "add"
            ? {
                start_s: Number(data.get("start")),
                end_s: Number(data.get("end")),
              }
            : kind === "split"
              ? { cut_s: Number(data.get("cut")) }
              : {}),
        },
      },
      {
        onSuccess: (ids) => {
          setCreated(ids as number[]);
          setOperation(operationId());
          form.reset();
        },
      },
    );
  }
  return (
    <details className="space-y-3 rounded-2xl border bg-card p-5">
      <summary>人工选片与样本分组</summary>
      <form onSubmit={submit} className="grid gap-3">
        <label>
          编辑操作{" "}
          <select
            className="native-select"
            value={kind}
            onChange={(e) => setKind(e.target.value)}
          >
            <option value="add">补选原片</option>
            <option value="split">拆分候选</option>
            <option value="merge">合并候选</option>
          </select>
        </label>
        {kind === "add" ? (
          <>
            <label>
              时间线开始秒数
              <Input name="start" type="number" step="any" min="0" required />
            </label>
            <label>
              时间线结束秒数
              <Input name="end" type="number" step="any" min="0" required />
            </label>
          </>
        ) : (
          <label>
            {kind === "split" ? "候选编号" : "本场候选编号（空格分隔）"}
            <Input name="parents" required />
          </label>
        )}
        {kind === "split" && (
          <label>
            时间线切点秒数
            <Input name="cut" type="number" min="0" step="any" required />
          </label>
        )}
        <label>
          编辑目标（可选）
          <Input name="goal" maxLength={200} />
        </label>
        <label>
          选择原因
          <Input name="reason" maxLength={500} required />
        </label>
        <Button type="submit" disabled={action.isPending}>
          生成待审候选
        </Button>
        {created.length > 0 && (
          <p role="status">已生成候选 {created.join("、")}</p>
        )}
      </form>
      {sample.isSuccess && (
        <div>
          本场样本用途　
          {sample.data === "holdout"
            ? "独立留出"
            : sample.data === "tuning"
              ? "策略调整"
              : "未指定"}
          {sample.data == null && (
            <div className="flex gap-2">
              {(["holdout", "tuning"] as const).map((split) => (
                <Button
                  key={split}
                  variant="outline"
                  disabled={action.isPending}
                  onClick={() =>
                    action.mutate(
                      {
                        path: base + "/editorial-sample?split=" + split,
                        method: "PUT",
                      },
                      { onSuccess: () => void sample.refetch() },
                    )
                  }
                >
                  {split === "holdout" ? "设为独立留出" : "用于策略调整"}
                </Button>
              ))}
            </div>
          )}
        </div>
      )}
    </details>
  );
}
