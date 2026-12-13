import { useState } from "react";
import { Link, useSearchParams } from "react-router";
import { useAction, useApi } from "@/api/client";
import type { components } from "@/api/schema";
import { SourceLocationButton } from "@/components/source-location";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { QueryState } from "@/components/workbench";
import { time } from "@/lib/data";

type S = components["schemas"];
type Edge = S["Edge"];
type Hit = S["EventHit"];
export const kinds = {
  chat: "普通弹幕",
  sc: "SC",
  guard: "上舰",
  gift: "礼物",
  speech: "完整转写",
};
export const relations = { reply: "回应", thanks: "答谢", fulfillment: "履约" };
const strengths = {
  explicit: "明确回指",
  possible: "待核对关联",
  topic: "仅话题相似",
  manual: "人工关联",
};
const states = {
  pending: "待确认",
  confirmed: "已确认",
  rejected: "已驳回",
  withdrawn: "已撤销",
};
const itemUrl = (sid: number, id: string) =>
  `/api/sessions/${sid}/interactions/${encodeURIComponent(id)}`;

export function InteractionLabel({ hit }: { hit: Hit }) {
  const e = hit.record.event;
  const stamp = e.media_offset_at || e.occurred || e.received;
  const basis = e.media_offset_at
    ? "导入媒体时间"
    : e.precision === "segment"
      ? "分段范围"
      : e.kind === "speech"
        ? "转写时间"
        : e.occurred
          ? "平台时间"
          : "接收时间";
  return (
    <>
      <span className="font-medium">
        {kinds[e.kind]} · {stamp ? `${basis} ${time(stamp)}` : "时间未知"}
        {e.kind === "speech" && e.until && ` – ${time(e.until)}`}
      </span>
      {e.source === "database" && <span> · 数据库留存记录</span>}
      {e.actor && <span> · {e.actor}</span>}
      {e.uid && <span>（{e.uid}）</span>}
      {e.receipts != null && e.receipts > 1 && (
        <span> · 收到 {e.receipts} 次</span>
      )}
      {e.identity === "conflict" && <span> · 平台编号有冲突</span>}
      <span className="block whitespace-pre-wrap break-words">{e.text}</span>
    </>
  );
}

function Picker({ sid, onPick }: { sid: number; onPick: (hit: Hit) => void }) {
  const [q, setQ] = useState("");
  const [kind, setKind] = useState("");
  const [offset, setOffset] = useState(0);
  const action = useAction();
  const path = `/api/sessions/${sid}/interactions`;
  const list = useApi<S["EventPage"]>(
    `${path}?q=${encodeURIComponent(q)}&offset=${offset}&limit=20${kind ? `&kind=${kind}` : ""}`,
    false,
  );
  const index = list.data?.index;
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Input
          aria-label="检索互动"
          className="max-w-xs"
          placeholder="搜索正文、昵称或账号"
          value={q}
          onChange={(e) => {
            setQ(e.target.value);
            setOffset(0);
          }}
        />
        <select
          aria-label="互动类型"
          className="native-select"
          value={kind}
          onChange={(e) => {
            setKind(e.target.value);
            setOffset(0);
          }}
        >
          <option value="">全部类型</option>
          {Object.entries(kinds).map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
        <Button
          variant="outline"
          disabled={action.isPending}
          onClick={() => action.mutate({ path: path + "/refresh" })}
        >
          {index ? "更新索引" : "建立互动索引"}
        </Button>
      </div>
      <QueryState query={list}>
        {index ? (
          <>
            <p className="text-sm text-muted-foreground">
              已核对原档互动 {index.observations} 次
              {!!index.database_observations &&
                ` · 数据库留存 ${index.database_observations} 条`}{" "}
              · 完整转写或无语音结果覆盖 {index.covered}/{index.total_segments}{" "}
              段{index.archive === "missing" && " · 缺少弹幕原档"}
              {index.missing_sequences.length > 0 &&
                ` · 待补转写分段：${index.missing_sequences.join("、")}`}
            </p>
            <ul className="divide-y">
              {list.data?.items.map((hit) => (
                <li key={hit.record.event.id}>
                  <button
                    className="w-full py-2 text-left hover:underline"
                    onClick={() => onPick(hit)}
                  >
                    <InteractionLabel hit={hit} />
                  </button>
                </li>
              ))}
            </ul>
            {list.data?.total === 0 && <p>没有匹配的互动。</p>}
            {list.data && list.data.total > 20 && (
              <div className="flex items-center gap-2">
                <Button
                  variant="outline"
                  disabled={!offset}
                  onClick={() => setOffset(offset - 20)}
                >
                  上一页
                </Button>
                <span>
                  {offset + 1}–{Math.min(offset + 20, list.data.total)} /{" "}
                  {list.data.total}
                </span>
                <Button
                  variant="outline"
                  disabled={offset + 20 >= list.data.total}
                  onClick={() => setOffset(offset + 20)}
                >
                  下一页
                </Button>
              </div>
            )}
          </>
        ) : (
          <p>建立索引后可查找采样前的弹幕和完整转写。</p>
        )}
      </QueryState>
    </div>
  );
}

function Source({ endpoint }: { endpoint?: S["Endpoint"] | null }) {
  const [params] = useSearchParams();
  if (!endpoint) return <p>来源记录不可用</p>;
  const { hit, location } = endpoint;
  const next = new URLSearchParams(params);
  next.delete("candidate");
  next.set("session", String(hit.session_id));
  next.set("interaction", hit.record.event.id);
  return (
    <div className="space-y-1">
      <Link
        className="underline"
        state={{ editorialOrigin: "事件关系" }}
        to={"/sessions?" + next}
      >
        场次 #{hit.session_id}
      </Link>
      <p>
        <InteractionLabel hit={hit} />
      </p>
      {!hit.record.active && <p>此记录已由后续索引替代</p>}
      {hit.record.event.precision === "segment" && (
        <p>仅有分段级时间，播放从整段开始。</p>
      )}
      {location ? (
        <SourceLocationButton value={location} />
      ) : (
        <p>原片位置待核对</p>
      )}
    </div>
  );
}

function Review({
  connection,
  onCorrect,
}: {
  connection: S["Connection"];
  onCorrect?: (e: Edge) => void;
}) {
  const edge = connection.edge;
  const [reason, setReason] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  const action = useAction();
  const path = `/api/interaction-links/${edge.id}`;
  const revisions = useApi<Edge[]>(path + "/history", false, showHistory);
  function decide(state: "confirmed" | "rejected" | "withdrawn") {
    action.mutate(
      {
        path,
        method: "PATCH",
        body: { state, expected: edge.version, reason: reason.trim() },
      },
      { onSuccess: () => setReason("") },
    );
  }
  return (
    <article className="space-y-2 rounded-lg border p-3">
      <p className="font-medium">
        {relations[edge.relation]} · {states[edge.state]} ·{" "}
        {strengths[edge.strength]}
      </p>
      <p>{edge.reason}</p>
      <div className="grid gap-3 sm:grid-cols-2">
        <Source endpoint={connection.source} />
        <Source endpoint={connection.target} />
      </div>
      <Input
        aria-label="审核关联的理由"
        placeholder="填写审核理由"
        maxLength={500}
        value={reason}
        onChange={(e) => setReason(e.target.value)}
      />
      <div className="flex flex-wrap gap-2">
        {(["confirmed", "rejected", "withdrawn"] as const).map((s) => (
          <Button
            key={s}
            variant="outline"
            disabled={!reason.trim() || action.isPending || s === edge.state}
            onClick={() => decide(s)}
          >
            {
              {
                confirmed: "确认关联",
                rejected: "驳回关联",
                withdrawn: "撤销关联",
              }[s]
            }
          </Button>
        ))}
        {onCorrect && edge.state !== "withdrawn" && (
          <Button variant="outline" onClick={() => onCorrect(edge)}>
            更正关联目标
          </Button>
        )}
        <Button variant="ghost" onClick={() => setShowHistory(!showHistory)}>
          {showHistory ? "收起审核历史" : "查看审核历史"}
        </Button>
      </div>
      {showHistory && (
        <QueryState query={revisions}>
          <ul>
            {revisions.data?.map((v) => (
              <li key={v.version}>
                #{v.version} · {states[v.state]} · {v.reason} ·{" "}
                {v.actor || "自动建议"}
              </li>
            ))}
          </ul>
        </QueryState>
      )}
    </article>
  );
}

function Selected({ sid, eid }: { sid: number; eid: string }) {
  const path = itemUrl(sid, eid);
  const details = useApi<S["EventDetails"]>(path, false);
  const action = useAction();
  const [targetSid, setTargetSid] = useState(String(sid));
  const [target, setTarget] = useState<Hit | null>(null);
  const [manual, setManual] = useState(false);
  const [old, setOld] = useState<Edge | null>(null);
  const [relation, setRelation] = useState<Edge["relation"]>("reply");
  const [reason, setReason] = useState("");
  const other = Number(targetSid);
  const valid = Number.isSafeInteger(other) && other > 0;
  const canLink =
    valid &&
    target?.session_id === other &&
    target?.record.event.id !== eid &&
    !!reason.trim();
  return (
    <div className="space-y-4 rounded-lg border p-3">
      <QueryState query={details}>
        {details.data && (
          <>
            <Source endpoint={details.data.selected} />
            <label>
              查找回应的场次编号{" "}
              <Input
                type="number"
                min="1"
                value={targetSid}
                className="max-w-40"
                onChange={(e) => {
                  setTargetSid(e.target.value);
                  setTarget(null);
                }}
              />
            </label>
            <div className="flex gap-2">
              <Button
                disabled={!valid || action.isPending}
                onClick={() =>
                  action.mutate({
                    path: `${path}/suggest?target_session=${other}`,
                  })
                }
              >
                查找可能的回应
              </Button>
              <Button
                variant="outline"
                onClick={() => {
                  setManual(!manual);
                  setOld(null);
                }}
              >
                手工关联
              </Button>
            </div>
            {manual && valid && (
              <div className="space-y-2">
                <p>
                  {old ? "更正目标" : "选择目标事件"} · 场次 #{other}
                </p>
                <Picker key={other} sid={other} onPick={setTarget} />
                {target && (
                  <p>
                    已选目标 · <InteractionLabel hit={target} />
                  </p>
                )}
                <select
                  aria-label="关联类型"
                  className="native-select"
                  value={relation}
                  onChange={(e) =>
                    setRelation(e.target.value as Edge["relation"])
                  }
                >
                  {Object.entries(relations).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </select>
                <Input
                  aria-label="关联理由"
                  placeholder="关联理由"
                  maxLength={500}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                />
                <Button
                  disabled={!canLink || action.isPending}
                  onClick={() =>
                    action.mutate(
                      {
                        path: old
                          ? `${path}/links/${old.id}/correct`
                          : `${path}/links`,
                        body: {
                          target_session: other,
                          target: target?.record.event.id,
                          relation,
                          reason: reason.trim(),
                          ...(old ? { expected: old.version } : {}),
                        },
                      },
                      {
                        onSuccess: () => {
                          setManual(false);
                          setOld(null);
                          setReason("");
                        },
                      },
                    )
                  }
                >
                  {old ? "保存更正" : "登记待确认关联"}
                </Button>
              </div>
            )}
            {details.data.links.length === 0 && <p>尚未匹配到关联。</p>}
            {details.data.links.map((c) => (
              <Review
                key={c.edge.id}
                connection={c}
                {...(c.edge.source === eid
                  ? {
                      onCorrect: (edge: Edge) => {
                        setOld(edge);
                        setRelation(edge.relation);
                        setManual(true);
                        setTarget(null);
                      },
                    }
                  : {})}
              />
            ))}
          </>
        )}
      </QueryState>
    </div>
  );
}

export function SessionInteractions({
  sid,
  initial,
}: {
  sid: number;
  initial: string | null;
}) {
  const [open, setOpen] = useState(Boolean(initial));
  const [selected, setSelected] = useState(initial || "");
  const valid = /^[0-9a-f]{64}$/.test(selected);
  return (
    <details
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
      className="space-y-3 rounded-2xl border bg-card p-5"
    >
      <summary className="cursor-pointer font-medium">互动与跨场次关联</summary>
      {open && (
        <>
          <Picker
            sid={sid}
            onPick={(hit) => setSelected(hit.record.event.id)}
          />
          {selected &&
            (valid ? (
              <Selected key={selected} sid={sid} eid={selected} />
            ) : (
              <p role="alert">互动编号无效，请重新选择互动。</p>
            ))}
        </>
      )}
    </details>
  );
}
