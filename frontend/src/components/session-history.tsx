import { useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router";
import { useAction, useApi, type Schemas } from "@/api/client";
import { SourceLocationButton } from "@/components/source-location";
import {
  InteractionLabel,
  kinds,
  relations,
} from "@/components/session-interactions";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { QueryState } from "@/components/workbench";

export function SessionHistory() {
  const [params, setParams] = useSearchParams();
  const [open, setOpen] = useState(params.has("history"));
  const saved = new URLSearchParams(params.get("history") || "");
  const archive = useApi<Schemas["ArchiveSession"][]>(
    "/api/history/sessions",
    false,
    open,
  );
  const page = useApi<Schemas["LocatedArchivePage"]>(
    "/api/history/search?" + saved,
    false,
    open && params.has("history"),
  );
  const action = useAction();
  const sessions = archive.data || [];
  const creators = new Map(
    sessions
      .filter((s) => s.creator)
      .map((s) => [JSON.stringify([s.platform, s.creator]), s]),
  );
  function apply(query: URLSearchParams) {
    const next = new URLSearchParams(params);
    next.set("history", query.toString());
    setParams(next);
  }
  function search(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const query = new URLSearchParams();
    for (const field of [
      "q",
      "hybrid",
      "session_id",
      "kind",
      "source",
      "relation",
      "since",
      "until",
    ]) {
      const value = String(form.get(field) || "").trim();
      if (value)
        query.set(
          field,
          ["since", "until"].includes(field)
            ? new Date(value).toISOString()
            : value,
        );
    }
    const selected = creators.get(String(form.get("creator")));
    if (selected?.creator) {
      query.set("platform", selected.platform);
      query.set("creator", selected.creator);
    }
    apply(query);
  }
  function dateValue(name: string) {
    const value = saved.get(name);
    if (!value) return "";
    const date = new Date(value);
    return Number.isFinite(date.getTime())
      ? new Date(date.getTime() - date.getTimezoneOffset() * 60000)
          .toISOString()
          .slice(0, 16)
      : "";
  }
  const offset = Number(saved.get("offset") || 0);
  function move(by: number) {
    const query = new URLSearchParams(saved);
    query.set("offset", String(Math.max(0, offset + by)));
    apply(query);
  }
  return (
    <details
      className="space-y-4 rounded-2xl border bg-card p-5"
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="cursor-pointer font-medium">跨场次历史检索</summary>
      {open && (
        <QueryState query={archive}>
          <form
            key={saved.toString()}
            onSubmit={search}
            className="grid gap-3 sm:grid-cols-2"
          >
            <label>
              关键词、观众昵称或编号
              <Input
                name="q"
                maxLength={200}
                defaultValue={saved.get("q") || ""}
              />
            </label>
            <label>
              <input
                type="checkbox"
                name="hybrid"
                value="true"
                defaultChecked={saved.get("hybrid") === "true"}
              />{" "}
              本地语义混合检索
            </label>
            <label>
              主播
              <select
                name="creator"
                defaultValue={
                  saved.has("creator")
                    ? JSON.stringify([
                        saved.get("platform"),
                        saved.get("creator"),
                      ])
                    : ""
                }
              >
                <option value="">全部主播</option>
                {[...creators].map(([k, s]) => (
                  <option key={k} value={k}>
                    {s.name || s.creator} · {s.platform} · {s.creator}
                  </option>
                ))}
              </select>
            </label>
            <label>
              场次
              <select
                name="session_id"
                defaultValue={saved.get("session_id") || ""}
              >
                <option value="">全部场次</option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    #{s.session_id} · {s.name || s.platform}
                  </option>
                ))}
              </select>
            </label>
            <label>
              证据类型
              <select name="kind" defaultValue={saved.get("kind") || ""}>
                <option value="">全部类型</option>
                {Object.entries(kinds).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label>
              证据来源
              <select name="source" defaultValue={saved.get("source") || ""}>
                <option value="">全部来源</option>
                <option value="archive">原始互动档案</option>
                <option value="database">数据库留存</option>
                <option value="transcript">完整转写</option>
              </select>
            </label>
            <label>
              已确认的关系
              <select
                name="relation"
                defaultValue={saved.get("relation") || ""}
              >
                <option value="">不限关系</option>
                {Object.entries(relations).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label>
              起始时间
              <Input
                type="datetime-local"
                name="since"
                defaultValue={dateValue("since")}
              />
            </label>
            <label>
              截止时间（不含）
              <Input
                type="datetime-local"
                name="until"
                defaultValue={dateValue("until")}
              />
            </label>
            <Button type="submit">搜索历史</Button>
          </form>
          {sessions.some((s) => !s.indexed) && (
            <details>
              <summary>
                待建立索引的场次（{sessions.filter((s) => !s.indexed).length}）
              </summary>
              {sessions
                .filter((s) => !s.indexed)
                .map((s) => (
                  <Button
                    key={s.session_id}
                    variant="outline"
                    disabled={action.isPending}
                    onClick={() =>
                      action.mutate({
                        path: `/api/sessions/${s.session_id}/interactions/refresh`,
                        success: "场次索引已更新",
                      })
                    }
                  >
                    为场次 #{s.session_id} 建立索引
                  </Button>
                ))}
            </details>
          )}
          {params.has("history") && (
            <QueryState query={page}>
              {page.data && (
                <>
                  <p>
                    {page.data.total} 条结果 · {page.data.indexed_sessions}{" "}
                    个场次已索引 · {page.data.pending_sessions} 个待建索引
                  </p>
                  {page.data.total === 0 && (
                    <p>已索引的场次中没有符合条件的记录。</p>
                  )}
                  {page.data.items.map(({ hit, location }) => {
                    const next = new URLSearchParams(params);
                    next.set("session", String(hit.session_id));
                    next.set("interaction", hit.record.event.id);
                    return (
                      <article
                        key={hit.record.event.id}
                        className="space-y-2 rounded-lg border p-3 text-sm"
                      >
                        <InteractionLabel hit={hit} />
                        <div className="flex flex-wrap gap-2">
                          <Button variant="outline" size="sm" asChild>
                            <Link to={"/sessions?" + next}>
                              查看场次 #{hit.session_id} 的互动
                            </Link>
                          </Button>
                          {location ? (
                            <SourceLocationButton value={location} />
                          ) : (
                            <span>原片位置未知</span>
                          )}
                        </div>
                      </article>
                    );
                  })}
                  {page.data.total > 30 && (
                    <div>
                      <Button
                        variant="ghost"
                        disabled={offset === 0}
                        onClick={() => move(-30)}
                      >
                        上一页
                      </Button>
                      <Button
                        variant="ghost"
                        disabled={offset + 30 >= page.data.total}
                        onClick={() => move(30)}
                      >
                        下一页
                      </Button>
                    </div>
                  )}
                </>
              )}
            </QueryState>
          )}
        </QueryState>
      )}
    </details>
  );
}
