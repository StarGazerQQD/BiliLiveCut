import { useState, type FormEvent } from "react";
import { useLocation, useNavigate } from "react-router";
import { EditorialBack } from "@/components/editorial-navigation";
import { useAction, useApi } from "@/api/client";
import { ConfirmButton, Page, QueryState } from "@/components/workbench";
import { obj } from "@/lib/data";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { CreateEntry } from "./create-entry";
import { Detail } from "./entry-detail";
import {
  card,
  categories,
  decisions,
  options,
  scoped,
  scopeNames,
  type Schema,
} from "./shared";

function readFilters(params: URLSearchParams) {
  const applied = new URLSearchParams();
  const q = params.get("q")?.trim();
  if (q) applied.set("q", q.slice(0, 200));
  if (params.get("hybrid") === "true") applied.set("hybrid", "true");
  for (const [key, values] of [
    ["category", categories],
    ["decision", decisions],
  ] as const) {
    const value = params.get(key);
    if (value && Object.hasOwn(values, value)) applied.set(key, value);
  }
  const scope = params.get("scope") ?? "";
  const session = params.get("session_id") ?? "";
  if (Object.hasOwn(scopeNames, scope)) {
    if (!scoped(scope)) applied.set("scope", scope);
    else if (
      /^[1-9]\d*$/.test(session) &&
      Number.isSafeInteger(Number(session))
    ) {
      applied.set("scope", scope);
      applied.set("session_id", session);
    }
  }
  const time = params.get("effective_at");
  if (time && Number.isFinite(Date.parse(time)))
    applied.set("effective_at", new Date(time).toISOString());
  return applied;
}

function localTime(value: string | null) {
  if (!value) return "";
  const time = new Date(value);
  return new Date(time.getTime() - time.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 19);
}

function ScopeFields({ applied }: { applied: URLSearchParams }) {
  const [scope, setScope] = useState(applied.get("scope") ?? "");
  return (
    <>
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
            max={Number.MAX_SAFE_INTEGER}
            name="session_id"
            defaultValue={applied.get("session_id") ?? ""}
            required
          />
        </label>
      )}
    </>
  );
}

export default function KnowledgePage() {
  const location = useLocation();
  const navigate = useNavigate();
  const params = new URLSearchParams(location.search);
  const applied = readFilters(params);
  const filters = applied.toString();
  const requested = Number(params.get("page"));
  const page =
    Number.isSafeInteger(requested) &&
    requested > 0 &&
    Number.isSafeInteger(requested * 25)
      ? requested - 1
      : 0;
  const entry = params.get("entry") ?? "";
  const selected = /^(?:[0-9a-f]{32}|[0-9a-f]{64})$/.test(entry) ? entry : "";
  function remember(query: URLSearchParams, index = 0, id = "") {
    const next = new URLSearchParams(query);
    if (index > 0) next.set("page", String(index + 1));
    if (id) next.set("entry", id);
    void navigate(
      { pathname: location.pathname, search: next.toString() },
      {
        replace: true,
        preventScrollReset: true,
        state: location.state,
      },
    );
  }
  const setSelected = (id: string) => remember(applied, page, id);
  const setPage = (value: number) => remember(applied, value);
  const search = useApi<Schema["SearchPage"]>(
    `/api/knowledge?limit=25&offset=${page * 25}&current_only=${!applied.has("decision")}&${filters}`,
    false,
  );
  const settings = useApi("/api/knowledge/accumulation", false);
  const action = useAction();
  const [indexed, setIndexed] = useState<number | null>(null);
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const params = new URLSearchParams();
    for (const key of [
      "q",
      "hybrid",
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
    remember(readFilters(params));
  }
  return (
    <Page
      title="知识库"
      description="查找直播中的证据、说法和编辑意见，核对来源并保存修订。"
      actions={
        <ConfirmButton
          title="重建知识库全文索引？"
          description="从已有修订重新生成所有连接共用的知识库索引，保留原始条目和历史修订。"
          confirm="确认重建"
          disabled={action.isPending}
          onConfirm={async () => {
            setIndexed(null);
            const result = await action.mutateAsync({
              path: "/api/knowledge/rebuild-index",
              success: "已重建全文索引",
            });
            const count = obj(result).revisions;
            if (typeof count === "number") setIndexed(count);
          }}
        >
          重建全文索引
        </ConfirmButton>
      }
    >
      <EditorialBack />
      {indexed !== null && <p role="status">本次重建已索引 {indexed} 条修订</p>}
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
      <form key={filters} onSubmit={submit} className={card}>
        <label>
          搜索知识
          <Input
            name="q"
            maxLength={200}
            defaultValue={applied.get("q") ?? ""}
          />
        </label>
        <div className="flex flex-wrap items-end gap-3">
          <ScopeFields applied={applied} />
          <label>
            <input
              type="checkbox"
              name="hybrid"
              value="true"
              defaultChecked={applied.get("hybrid") === "true"}
            />{" "}
            本地语义混合检索
          </label>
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
              step="1"
              defaultValue={localTime(applied.get("effective_at"))}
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
            {(page > 0 || search.data.total > 25) && (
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
