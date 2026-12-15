import { useState } from "react";
import { Link } from "react-router";
import { useAction, useApi } from "@/api/client";
import { QueryState } from "@/components/workbench";
import { SourceLocationButton } from "@/components/source-location";
import { SourceReplayPanel } from "@/components/source-replay";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { time } from "@/lib/data";
import {
  actions,
  card,
  categories,
  decisions,
  forms,
  scopeNames,
  type Schema,
} from "./shared";

function TermUses({ id, sequence }: { id: string; sequence: number }) {
  const [offset, setOffset] = useState(0);
  const query = useApi<Schema["VocabularyUse"][]>(
    `/api/knowledge/${id}/uses?sequence=${sequence}&offset=${offset}`,
    false,
  );
  return (
    <QueryState query={query}>
      {query.data?.length ? (
        <ul>
          {query.data.map((item) => (
            <li key={item.kind + item.reference + item.status}>
              {
                (
                  {
                    transcript: "转写修订",
                    corrected_transcript: "继承原识别依据的人工修订",
                    window: "热点窗口",
                    summary: "摘要",
                    model_request: "模型请求",
                    approval: "审批记录",
                  } as Record<string, string>
                )[item.kind]
              }{" "}
              {item.reference} ·{" "}
              {(
                {
                  applied: "已替换文本",
                  supplied: "已传给引擎",
                  truncated: "提示被裁剪",
                  split: "引擎拆词",
                  response_received: "已收到服务商回复",
                  unconfirmed: "送达未确认",
                  not_invoked: "未调用",
                  unsupported: "引擎未确认支持",
                  source_revision: "引用该转写",
                } as Record<string, string>
              )[item.status.replace(/^inherited_/, "")] ?? item.status}
            </li>
          ))}
        </ul>
      ) : (
        <p>本页没有已登记的使用记录。</p>
      )}
      {offset > 0 && (
        <Button variant="link" onClick={() => setOffset(offset - 50)}>
          上一页
        </Button>
      )}
      {query.data?.length === 50 && (
        <Button variant="link" onClick={() => setOffset(offset + 50)}>
          下一页
        </Button>
      )}
    </QueryState>
  );
}

export function Detail({
  id,
  open,
}: {
  id: string;
  open: (id: string) => void;
}) {
  const [sequence, setSequence] = useState<number | null>(null);
  const [showUses, setShowUses] = useState(false);
  const query = useApi<Schema["EntryDetail"]>(
    "/api/knowledge/" + id + (sequence === null ? "" : "?sequence=" + sequence),
    false,
  );
  const action = useAction();
  const [draft, setDraft] = useState<{
    expected: number;
    text: string;
    term: string;
    variant: string;
  } | null>(null);
  const entry =
    sequence === null
      ? query.data?.history.at(-1)
      : query.data?.history.find((v) => v.sequence === sequence);
  function review(kind: "correct" | "confirm" | "withdraw") {
    if (!entry) return;
    action.mutate(
      {
        path: "/api/knowledge/" + id,
        method: "PATCH",
        body: {
          expected: kind === "correct" ? draft?.expected : entry.sequence,
          action: kind,
          ...(kind === "correct"
            ? {
                correction: {
                  ...entry.statement,
                  body: draft?.text,
                  vocabulary: draft?.term
                    ? { term: draft.term, variant: draft.variant || null }
                    : null,
                },
              }
            : {}),
        },
      },
      {
        onSuccess: () => {
          setDraft(null);
          void query.refetch();
        },
        onError: () => void query.refetch(),
      },
    );
  }
  return (
    <QueryState query={query}>
      {entry && (
        <section className={card}>
          <h2 className="text-lg font-semibold">{entry.statement.topic}</h2>
          <p className="whitespace-pre-wrap">{entry.statement.body}</p>
          {entry.statement.vocabulary && (
            <>
              <p>
                转写标准词　{entry.statement.vocabulary.term}
                {entry.statement.vocabulary.variant &&
                  `（替换 ${entry.statement.vocabulary.variant}）`}
              </p>
              <Button variant="link" onClick={() => setShowUses(!showUses)}>
                {showUses ? "收起" : "查看"}本版本使用记录
              </Button>
              {showUses && (
                <TermUses
                  key={entry.entry + entry.sequence}
                  id={entry.entry}
                  sequence={entry.sequence}
                />
              )}
            </>
          )}
          <p>
            {scopeNames[entry.scope.kind]} {entry.scope.label} ·{" "}
            {categories[entry.statement.category]} ·{" "}
            {forms[entry.statement.form]} · {decisions[entry.decision]}
          </p>
          {(entry.statement.effective_from ||
            entry.statement.effective_until) && (
            <p>
              有效时间　
              {entry.statement.effective_from
                ? time(entry.statement.effective_from)
                : "不限"}{" "}
              至{" "}
              {entry.statement.effective_until
                ? time(entry.statement.effective_until)
                : "不限"}
            </p>
          )}
          {sequence !== null && (
            <p>
              正在查看第 {sequence} 版{" "}
              <Button variant="link" onClick={() => setSequence(null)}>
                回到当前版本
              </Button>
            </p>
          )}
          {sequence === null && entry.decision !== "withdrawn" && (
            <div className="flex flex-wrap gap-2">
              {entry.decision === "pending" && (
                <Button
                  disabled={action.isPending}
                  onClick={() => review("confirm")}
                >
                  确认记录
                </Button>
              )}
              <Button
                variant="outline"
                disabled={action.isPending}
                onClick={() =>
                  setDraft({
                    expected: entry.sequence,
                    text: entry.statement.body,
                    term: entry.statement.vocabulary?.term ?? "",
                    variant: entry.statement.vocabulary?.variant ?? "",
                  })
                }
              >
                纠正内容
              </Button>
              <Button
                variant="outline"
                disabled={action.isPending}
                onClick={() => review("withdraw")}
              >
                撤销记录
              </Button>
            </div>
          )}
          {sequence === null && draft && (
            <div className="space-y-2">
              <label>
                修订内容
                <textarea
                  className="w-full rounded-md border bg-background p-2"
                  value={draft.text}
                  onChange={(e) => setDraft({ ...draft, text: e.target.value })}
                />
              </label>
              {entry.statement.category === "knowledge" &&
                ["creator", "session"].includes(entry.scope.kind) && (
                  <>
                    <label>
                      转写标准词
                      <Input
                        maxLength={200}
                        value={draft.term}
                        onChange={(e) =>
                          setDraft({ ...draft, term: e.target.value })
                        }
                      />
                    </label>
                    <label>
                      误写（可选）
                      <Input
                        maxLength={200}
                        value={draft.variant}
                        onChange={(e) =>
                          setDraft({ ...draft, variant: e.target.value })
                        }
                      />
                    </label>
                  </>
                )}
              {draft.expected !== entry.sequence && (
                <p role="alert">
                  记录已更新。核对上方新版本后，可保留草稿继续修改。
                  <Button
                    variant="link"
                    onClick={() =>
                      setDraft({ ...draft, expected: entry.sequence })
                    }
                  >
                    使用最新版本
                  </Button>
                </p>
              )}
              <Button
                disabled={
                  action.isPending ||
                  !draft.text.trim() ||
                  draft.expected !== entry.sequence ||
                  entry.decision === "withdrawn"
                }
                onClick={() => review("correct")}
              >
                保存纠正
              </Button>
            </div>
          )}
          <h3 className="font-medium">来源</h3>
          <p>
            {entry.origin === "model"
              ? "最初来源为模型推断"
              : "最初来源为人工记录"}
            {entry.actor && " · " + entry.actor + " " + actions[entry.action]}
          </p>
          {query.data?.sources.map((s) => (
            <div
              className="space-y-1 border-l pl-3"
              key={s.evidence.root + (s.evidence.revision || "")}
            >
              <p>
                {s.evidence.kind === "audio" ? "原片录音" : "直播弹幕"} ·{" "}
                {s.state === "located"
                  ? "已登记"
                  : s.state === "ambiguous"
                    ? "归属待核对"
                    : s.state === "revision_missing"
                      ? "此副本缺少引用的转写版本"
                      : "来源缺失"}
              </p>
              {s.evidence.observed_at && <p>{time(s.evidence.observed_at)}</p>}
              {s.excerpt && <p className="whitespace-pre-wrap">{s.excerpt}</p>}
              {s.location && <SourceLocationButton value={s.location} />}
              {s.state === "located" && s.local && (
                <Link
                  className="block underline"
                  state={{ editorialOrigin: "知识记录" }}
                  to={`/sessions?session=${s.local.session_id}#editorial-reanalysis`}
                >
                  查看来源场次并重评
                </Link>
              )}
              {s.local?.kind === "audio" && s.state !== "ambiguous" && (
                <SourceReplayPanel
                  session={s.local.session_id}
                  segment={s.local.row_id}
                />
              )}
            </div>
          ))}
          {query.data?.conflicts.map((v) => (
            <button
              type="button"
              className="block text-left underline"
              key={v.entry}
              onClick={() => open(v.entry)}
            >
              其他解释（{decisions[v.decision]}）　{v.statement.body}
            </button>
          ))}
          {query.data?.first_occurrence && (
            <button
              type="button"
              className="underline"
              onClick={() => open(query.data!.first_occurrence!.entry)}
            >
              本库最早收录的出现记录 ·{" "}
              {time(query.data.first_occurrence.recorded_at)}
            </button>
          )}
          <details>
            <summary>修订历史（{query.data?.history.length}）</summary>
            {query.data?.history.map((v) => (
              <p className="mt-2" key={v.sequence}>
                第 {v.sequence} 版 · {actions[v.action]} · {time(v.recorded_at)}{" "}
                · {v.actor || "模型"}
                <br />
                {v.statement.body}
                <Button variant="link" onClick={() => setSequence(v.sequence)}>
                  查看第 {v.sequence} 版来源
                </Button>
              </p>
            ))}
          </details>
        </section>
      )}
    </QueryState>
  );
}
