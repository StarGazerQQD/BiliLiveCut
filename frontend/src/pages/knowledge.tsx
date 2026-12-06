import { useState } from "react";
import type { FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router";
import { EditorialBack } from "@/components/editorial-navigation";
import { useAction, useApi } from "@/api/client";
import type { components } from "@/api/schema";
import { Page, QueryState } from "@/components/workbench";
import { SourceLocationButton } from "@/components/source-location";
import { SourceReplayPanel } from "@/components/source-replay";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { time } from "@/lib/data";

type Schema = components["schemas"];
type Version = Schema["Version"];
type LocalSource = Schema["LocalSource"];
type Scope = Schema["Scope"]["kind"];
const scopeNames = {
  global: "全局",
  creator: "主播",
  room: "房间",
  session: "场次",
  user: "我的偏好",
};
const categories = {
  evidence: "原始证据",
  relation: "事件关系",
  knowledge: "知识",
  feedback: "编辑反馈",
};
const forms = {
  statement: "陈述",
  definition: "梗的解释",
  alias: "别名",
  occurrence: "出现记录",
};
const decisions = {
  pending: "待确认",
  confirmed: "已确认",
  withdrawn: "已撤销",
};
const actions = {
  create: "创建",
  propose: "更新模型建议",
  confirm: "确认",
  correct: "纠正",
  withdraw: "撤销",
};
const scoped = (scope: string) =>
  ["creator", "room", "session"].includes(scope);
const options = (names: Record<string, string>) =>
  Object.entries(names).map(([value, label]) => (
    <option key={value} value={value}>
      {label}
    </option>
  ));
const card = "space-y-3 rounded-xl border bg-card p-4";

function CreateEntry({ onCreated }: { onCreated: (entry: string) => void }) {
  const action = useAction();
  const [scope, setScope] = useState<Scope>("global");
  const [category, setCategory] = useState("knowledge");
  const [sources, setSources] = useState<LocalSource[]>([]);
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const instant = (name: string) =>
      data.get(name) ? new Date(String(data.get(name))).toISOString() : null;
    action.mutate(
      {
        path: "/api/knowledge",
        body: {
          scope,
          session_id: scoped(scope) ? Number(data.get("session")) : null,
          statement: {
            topic: data.get("topic"),
            body: data.get("body"),
            category: data.get("category"),
            form: data.get("form"),
            vocabulary: data.get("term")
              ? {
                  term: data.get("term"),
                  variant: data.get("variant") || null,
                }
              : null,
            effective_from: instant("from"),
            effective_until: instant("until"),
          },
          sources,
        },
      },
      {
        onSuccess: (result) => {
          form.reset();
          setScope("global");
          setCategory("knowledge");
          setSources([]);
          onCreated((result as Version).entry);
        },
      },
    );
  }
  return (
    <details className={card}>
      <summary className="cursor-pointer font-medium">添加记录</summary>
      <form className="grid gap-3" onSubmit={submit}>
        <div className="flex flex-wrap gap-3">
          <label>
            范围{" "}
            <select
              className="native-select"
              value={scope}
              onChange={(e) => setScope(e.target.value as Scope)}
            >
              {options(scopeNames)}
            </select>
          </label>
          {scoped(scope) && (
            <label>
              归属场次编号{" "}
              <Input name="session" type="number" min="1" required />
            </label>
          )}
          <label>
            类型{" "}
            <select
              name="category"
              className="native-select"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              {options(categories)}
            </select>
          </label>
          <label>
            记录形式{" "}
            <select name="form" className="native-select">
              {options(forms)}
            </select>
          </label>
        </div>
        <label>
          主题
          <Input name="topic" required maxLength={200} />
        </label>
        <label>
          内容
          <textarea
            className="w-full rounded-md border bg-background p-2"
            name="body"
            required
            maxLength={8000}
          />
        </label>
        {category === "knowledge" &&
          (scope === "creator" || scope === "session") && (
            <details>
              <summary>用于后续转写的词条</summary>
              <label>
                标准词
                <Input name="term" maxLength={200} />
              </label>
              <label>
                识别后需要替换的误写（可选）
                <Input name="variant" maxLength={200} />
              </label>
              <p>确认后，标准词会随本范围内后续转写的提示发送给所选引擎。</p>
            </details>
          )}
        <details>
          <summary>有效时间</summary>
          <div className="flex flex-wrap gap-3">
            <label>
              开始
              <Input name="from" type="datetime-local" />
            </label>
            <label>
              截止
              <Input name="until" type="datetime-local" />
            </label>
          </div>
        </details>
        {sources.map((source, i) => (
          <div key={i} className="flex flex-wrap items-end gap-2">
            <label>
              素材类型{" "}
              <select
                className="native-select"
                value={source.kind}
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i
                        ? { ...s, kind: e.target.value as LocalSource["kind"] }
                        : s,
                    ),
                  )
                }
              >
                <option value="audio">原片录音</option>
                <option value="chat">弹幕</option>
              </select>
            </label>
            <label>
              素材场次
              <Input
                type="number"
                value={source.session_id || ""}
                min="1"
                required
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i
                        ? { ...s, session_id: Number(e.target.value) }
                        : s,
                    ),
                  )
                }
              />
            </label>
            <label>
              {source.kind === "audio" ? "分段编号" : "弹幕编号"}
              <Input
                type="number"
                value={source.row_id || ""}
                min="1"
                required
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i ? { ...s, row_id: Number(e.target.value) } : s,
                    ),
                  )
                }
              />
            </label>
            <Button
              type="button"
              variant="ghost"
              onClick={() => setSources(sources.filter((_, j) => j !== i))}
            >
              移除来源
            </Button>
          </div>
        ))}
        <div className="flex gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={sources.length >= 32}
            onClick={() =>
              setSources([
                ...sources,
                { kind: "audio", session_id: 0, row_id: 0 },
              ])
            }
          >
            关联素材
          </Button>
          <Button type="submit" disabled={action.isPending}>
            保存记录
          </Button>
        </div>
      </form>
    </details>
  );
}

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

function Detail({ id, open }: { id: string; open: (id: string) => void }) {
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

export default function KnowledgePage() {
  const location = useLocation();
  const navigate = useNavigate();
  const initial = new URLSearchParams(location.search);
  const defaults = new URLSearchParams();
  if (
    initial.get("scope") === "session" &&
    /^[1-9]\d*$/.test(initial.get("session_id") ?? "")
  ) {
    defaults.set("scope", "session");
    defaults.set("session_id", initial.get("session_id")!);
  }
  const saved = location.state?.knowledgeSearch;
  const applied = new URLSearchParams(saved?.filters ?? defaults);
  const filters = applied.toString();
  const page = Number(saved?.page ?? 0);
  const selected = String(saved?.selected ?? "");
  const [scope, setScope] = useState(applied.get("scope") ?? "");
  function remember(
    changes: Partial<{
      filters: string;
      page: number;
      selected: string;
      localTime: string;
    }>,
  ) {
    void navigate(location.pathname + location.search, {
      replace: true,
      preventScrollReset: true,
      state: {
        ...location.state,
        knowledgeSearch: { ...saved, filters, page, selected, ...changes },
      },
    });
  }
  const setSelected = (id: string) => remember({ selected: id });
  const setPage = (value: number) => remember({ page: value });
  const search = useApi<Schema["SearchPage"]>(
    `/api/knowledge?limit=25&offset=${page * 25}&current_only=${!applied.has("decision")}&${filters}`,
    false,
  );
  const settings = useApi<Schema["Accumulation"]>(
    "/api/knowledge/accumulation",
    false,
  );
  const action = useAction();
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const params = new URLSearchParams();
    for (const key of [
      "q",
      "category",
      "decision",
      "scope",
      "session_id",
      "effective_at",
    ]) {
      const v = String(f.get(key) || "").trim();
      if (v)
        params.set(key, key === "effective_at" ? new Date(v).toISOString() : v);
    }
    remember({
      page: 0,
      selected: "",
      filters: params.toString(),
      localTime: String(f.get("effective_at") || ""),
    });
  }
  return (
    <Page
      title="知识库"
      description="查找直播中的证据、说法和编辑意见，核对来源并保存修订。"
    >
      <EditorialBack />
      <QueryState query={settings}>
        {settings.data && (
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={settings.data.enabled}
              disabled={action.isPending}
              onChange={(e) =>
                action.mutate({
                  path: "/api/knowledge/accumulation",
                  method: "PUT",
                  body: { enabled: e.target.checked },
                })
              }
            />{" "}
            自动积累后续分段摘要（待确认）
          </label>
        )}
      </QueryState>
      <CreateEntry onCreated={setSelected} />
      <form onSubmit={submit} className={card}>
        <label>
          搜索知识
          <Input
            name="q"
            maxLength={200}
            defaultValue={applied.get("q") ?? ""}
          />
        </label>
        <div className="flex flex-wrap items-end gap-3">
          <label>
            检索范围{" "}
            <select
              className="native-select"
              name="scope"
              value={scope}
              onChange={(e) => setScope(e.target.value)}
            >
              <option value="">全部范围</option>
              {options(scopeNames)}
            </select>
          </label>
          {scoped(scope) && (
            <label>
              参考场次编号
              <Input
                type="number"
                min="1"
                name="session_id"
                defaultValue={applied.get("session_id") ?? ""}
                required
              />
            </label>
          )}
          <label>
            筛选类型{" "}
            <select
              className="native-select"
              name="category"
              defaultValue={applied.get("category") ?? ""}
            >
              <option value="">全部类型</option>
              {options(categories)}
            </select>
          </label>
          <label>
            确认状态{" "}
            <select
              className="native-select"
              name="decision"
              defaultValue={applied.get("decision") ?? ""}
            >
              <option value="">当前记录</option>
              {options(decisions)}
            </select>
          </label>
          <label>
            有效时点
            <Input
              name="effective_at"
              type="datetime-local"
              defaultValue={saved?.localTime ?? ""}
            />
          </label>
          <Button type="submit">查询</Button>
        </div>
      </form>
      <QueryState query={search}>
        {search.data && (
          <div className={card}>
            <h2 className="font-medium">{search.data.total} 条记录</h2>
            {search.data.items.map((v) => (
              <button
                type="button"
                key={v.entry}
                className="block w-full border-t pt-2 text-left"
                onClick={() => setSelected(v.entry)}
              >
                <strong>{v.statement.topic}</strong>　{scopeNames[v.scope.kind]}{" "}
                · {decisions[v.decision]} · {v.scope.label}　
                {v.action === "correct"
                  ? "人工纠正"
                  : v.origin === "model"
                    ? "模型推断"
                    : "人工记录"}
                <span className="block line-clamp-2">{v.statement.body}</span>
              </button>
            ))}
            {search.data.total > 25 && (
              <div className="flex gap-2">
                <Button
                  variant="outline"
                  disabled={!page}
                  onClick={() => setPage(page - 1)}
                >
                  上一页
                </Button>
                <Button
                  variant="outline"
                  disabled={(page + 1) * 25 >= search.data.total}
                  onClick={() => setPage(page + 1)}
                >
                  下一页
                </Button>
              </div>
            )}
          </div>
        )}
      </QueryState>
      {selected && <Detail key={selected} id={selected} open={setSelected} />}
    </Page>
  );
}
