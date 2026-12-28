import { useState } from "react";
import { Link, useSearchParams } from "react-router";
import { ChevronLeft, ChevronRight, Play } from "lucide-react";
import { toast } from "sonner";
import { useAction, useApi } from "@/api/client";
import { useAuth } from "@/api/auth";
import {
  duration,
  number,
  obj,
  rows,
  sessionSource,
  text,
  time,
} from "@/lib/data";
import {
  ConfirmButton,
  Empty,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { Evidence } from "./shared";
import { MergeAdjacent, PeakPlayer, TriageInfo } from "./triage";

export function ReviewQueuePage() {
  const [params, setParams] = useSearchParams();
  const status = params.get("status") || "pending";
  const rawOffset = Number(params.get("offset"));
  const offset =
    Number.isSafeInteger(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
  const mine = params.get("mine") === "1";
  const triage = params.get("triage") || "none";
  const [selected, setSelected] = useState<number[]>([]);
  const [batchReason, setBatchReason] = useState("");
  const [batchGoal, setBatchGoal] = useState("");
  const [audit, setAudit] = useState(false);
  const query = useApi(
    `/review/api/queue?status=${encodeURIComponent(status)}&mine=${mine}&limit=30&offset=${offset}${triage === "none" ? "" : "&triage=" + encodeURIComponent(triage)}`,
    10000,
  );
  const auth = useAuth();
  const action = useAction();
  const data = obj(query.data);
  const items = rows(data.items);
  const low = items
    .filter((item) => item.eligible === true)
    .map((item) => number(item.id));
  const chosen = items.filter((item) => selected.includes(number(item.id)));
  const revisionKey = items
    .map((row) =>
      [row.id, row.triage_revision, row.preview_start, row.preview_end].join(
        "/",
      ),
    )
    .join(",");
  const auditQuery = useApi(
    "/review/api/audit?limit=100",
    false,
    audit && auth.role === "admin",
  );
  function filter(next: Record<string, string>) {
    setSelected([]);
    setParams({ ...Object.fromEntries(params), ...next });
  }
  async function batch(kind: string, ids = selected) {
    const result = await action.mutateAsync({
      path: "/api/candidates/batch",
      body: {
        action: kind,
        candidate_ids: ids,
        ...(kind === "reject_low"
          ? {
              triage_revisions: Object.fromEntries(
                items
                  .filter((row) => ids.includes(number(row.id)))
                  .map((row) => [String(row.id), row.triage_revision]),
              ),
              goal: batchGoal.trim() || undefined,
            }
          : {}),
        ...(["approve", "reject"].includes(kind)
          ? {
              reason: batchReason.trim() || undefined,
              goal: batchGoal.trim() || undefined,
            }
          : {}),
      },
    });
    const failures = rows(obj(result).failed);
    setSelected(failures.map((entry) => number(entry.candidate_id)));
    if (!failures.length) {
      setBatchReason("");
      setBatchGoal("");
    }
    if (failures.length)
      toast.error(
        failures
          .map((entry) => `#${entry.candidate_id} ${entry.error}`)
          .join("；"),
      );
  }
  return (
    <Page
      eyebrow="PRODUCE / REVIEW"
      title="人工审片"
      description="把算法找到的片刻，交给人的判断。领取后再修改，避免多人同时覆盖。"
      actions={
        <>
          <Refresh refresh={query.refetch} />
          {auth.role === "admin" && (
            <Button variant="outline" onClick={() => setAudit(!audit)}>
              审核审计
            </Button>
          )}
        </>
      }
    >
      <div className="flex flex-wrap gap-2">
        {[
          ["pending", "待审核"],
          ["claimed", "已领取"],
          ["reviewed", "已审核"],
          ["all", "全部"],
        ].map(([value, label]) => (
          <Button
            key={value}
            variant={status === value ? "default" : "outline"}
            size="sm"
            onClick={() => filter({ status: value, offset: "0" })}
          >
            {label}
            {obj(data.counts)[value] !== undefined && (
              <span className="ml-1 opacity-70">
                {number(obj(data.counts)[value])}
              </span>
            )}
          </Button>
        ))}
        <label className="ml-auto flex items-center gap-2 text-sm">
          <Checkbox
            checked={mine}
            onCheckedChange={(next) =>
              filter({ mine: next ? "1" : "0", offset: "0" })
            }
          />
          只看我的领取
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <label>
          分流方式{" "}
          <select
            className="native-select"
            value={triage}
            onChange={(event) =>
              filter({ triage: event.target.value, offset: "0" })
            }
          >
            <option value="none">按创建时间</option>
            <option value="advice">按编辑建议</option>
            <option value="topic">按同场话题</option>
            <option value="confidence">按语义置信度</option>
            {auth.role === "admin" && <option value="low">低置信待确认</option>}
          </select>
        </label>
        {triage !== "none" && (
          <span className="text-xs text-muted-foreground">
            语义置信度低于 0.4 为低，达到 0.75 为高。请先试听再决定。
          </span>
        )}
        {auth.role === "admin" && triage === "low" && low.length > 0 && (
          <ConfirmButton
            key={revisionKey}
            title={`确认驳回本页 ${low.length} 条候选？`}
            description={`请核对候选编号 ${low.join("、")}。已领取、已调整或证据变化的项目会跳过。`}
            destructive
            disabled={action.isPending}
            onConfirm={() => batch("reject_low", low)}
          >
            驳回本页低置信候选
          </ConfirmButton>
        )}
      </div>
      {triage !== "none" && (
        <PeakPlayer key={params.toString()} items={items} />
      )}
      {selected.length > chosen.length && (
        <Button variant="outline" onClick={() => setSelected([])}>
          队列已变化，请清除原选择并重新核对
        </Button>
      )}
      {selected.length > 0 &&
        chosen.length === selected.length &&
        auth.role === "admin" && (
          <div className="selection-bar" key={revisionKey}>
            <span className="mr-auto text-sm">
              已选择 {selected.length} 个候选
            </span>
            {triage === "low" ? (
              <span>驳回原因固定为“低置信假高能”</span>
            ) : (
              <label>
                批量审核原因
                <input
                  className="native-select"
                  value={batchReason}
                  maxLength={2000}
                  onChange={(e) => setBatchReason(e.target.value)}
                />
              </label>
            )}
            <label>
              编辑目标
              <input
                className="native-select"
                value={batchGoal}
                maxLength={200}
                onChange={(e) => setBatchGoal(e.target.value)}
              />
            </label>
            {triage !== "none" && chosen.length === selected.length && (
              <MergeAdjacent
                key={selected.join(",")}
                parents={chosen}
                clear={() => setSelected([])}
              />
            )}
            {(triage === "low"
              ? [["reject", "驳回所选低置信候选"]]
              : [
                  ["approve", "通过并渲染"],
                  ["reject", "拒绝"],
                  ["publish", "标记就绪"],
                  ["delete", "删除"],
                ]
            ).map(([value, label]) => (
              <ConfirmButton
                key={value}
                title={`${label}选中的候选？`}
                description="逐项执行并显示失败项。涉及上传的结果请到上传页面核对。"
                destructive={value === "delete"}
                disabled={action.isPending}
                onConfirm={() =>
                  batch(
                    value === "reject" && triage === "low"
                      ? "reject_low"
                      : value,
                  )
                }
              >
                {label}
              </ConfirmButton>
            ))}
          </div>
        )}
      <QueryState query={query}>
        {items.length ? (
          <div className="space-y-3">
            {items.map((item) => (
              <Card key={text(item.id)} className="gap-0 py-0 shadow-none">
                <CardContent className="flex items-start gap-4 p-5">
                  {auth.role === "admin" && (
                    <Checkbox
                      aria-label={`选择候选 ${item.id}`}
                      checked={selected.includes(number(item.id))}
                      onCheckedChange={(next) =>
                        setSelected(
                          next
                            ? [...selected, number(item.id)]
                            : selected.filter((id) => id !== item.id),
                        )
                      }
                    />
                  )}
                  <span className="grid size-11 shrink-0 place-items-center rounded-xl bg-primary/8 text-primary">
                    <Play className="size-5" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Link
                        className="font-semibold hover:text-primary"
                        to={`/review/${item.id}`}
                      >
                        候选 #{text(item.id)}
                      </Link>
                      <Status value={item.review_status || item.status} />
                      {item.blinded ? (
                        <Badge variant="outline">盲审</Badge>
                      ) : null}
                    </div>
                    <TriageInfo item={item} />
                    <p className="mt-2 line-clamp-2 text-sm leading-6 text-muted-foreground">
                      {text(
                        item.reason,
                        item.blinded
                          ? "评分和推荐理由已隐藏，请独立判断。"
                          : "等待人工判断",
                      )}
                    </p>
                    <p className="mt-3 text-xs text-muted-foreground">
                      场次 #{text(item.session_id)} · {sessionSource(item)} ·{" "}
                      {time(item.start_ts)} ·{" "}
                      {duration(
                        (Date.parse(text(item.end_ts)) -
                          Date.parse(text(item.start_ts))) /
                          1000,
                      )}
                      {obj(item.claim).active
                        ? ` · ${text(obj(item.claim).claimed_by)} 正在审核`
                        : ""}
                      {item.score !== null && item.score !== undefined
                        ? ` · 评分 ${number(item.score).toFixed(3)}`
                        : ""}
                    </p>
                  </div>
                  <Button asChild size="sm" variant="outline">
                    <Link to={`/review/${item.id}`}>
                      开始审片
                      <ChevronRight className="size-3" />
                    </Link>
                  </Button>
                </CardContent>
              </Card>
            ))}
          </div>
        ) : (
          <Empty
            title="当前没有待审候选"
            description="录制或导入分析完成后，候选会出现在这里。也可以切换状态查看已经处理的项目。"
          />
        )}
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span>
            共 {number(data.total)} 项 · 第 {Math.floor(offset / 30) + 1} 页
          </span>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={offset === 0}
              onClick={() =>
                filter({ offset: String(Math.max(0, offset - 30)) })
              }
            >
              <ChevronLeft className="size-3" />
              上一页
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={!data.has_more}
              onClick={() => filter({ offset: String(offset + 30) })}
            >
              下一页
              <ChevronRight className="size-3" />
            </Button>
          </div>
        </div>
      </QueryState>
      {audit && (
        <Card>
          <CardContent>
            <h2 className="mb-4 font-semibold">审核操作记录</h2>
            <QueryState query={auditQuery}>
              <Evidence value={auditQuery.data} />
            </QueryState>
          </CardContent>
        </Card>
      )}
    </Page>
  );
}

export default ReviewQueuePage;
