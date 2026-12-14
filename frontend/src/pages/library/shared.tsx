import type { ReactNode } from "react";
import { Link, useSearchParams } from "react-router";
import { EditorialBack } from "@/components/editorial-navigation";
import { ApiError, useApi } from "@/api/client";
import { authHeaders, expireAuth } from "@/api/auth";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Empty, QueryState, Refresh } from "@/components/workbench";
import { number, rows, sessionSource, text, time } from "@/lib/data";

export async function download(path: string, filename: string) {
  const response = await fetch(path, {
    credentials: "same-origin",
    headers: authHeaders(),
  });
  if (!response.ok) {
    if (response.status === 401) expireAuth();
    let message = `下载失败（${response.status}）`;
    try {
      const value = await response.json();
      message = value.detail || message;
    } catch {
      /* Keep the HTTP diagnostic. */
    }
    throw new ApiError(message, response.status);
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

export function SessionPicker({
  value,
  onChange,
}: {
  value: string;
  onChange: (value: string) => void;
}) {
  const query = useApi("/api/sessions/history", 15000);
  return (
    <select
      className="native-select max-w-xs"
      aria-label="筛选录制场次"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    >
      <option value="">全部场次</option>
      {rows(query.data).map((session) => (
        <option key={text(session.session_id)} value={text(session.session_id)}>
          #{text(session.session_id)} · {sessionSource(session)}
          {session.session_title || session.title
            ? ` · ${text(session.session_title || session.title)}`
            : ""}
        </option>
      ))}
    </select>
  );
}

export const LIBRARY_PAGE_SIZE = 30;
export const SESSION_PAGE_SIZE = 12;

export function useLibraryState(kind: "transcripts" | "clips") {
  const [params, setParams] = useSearchParams();
  const session = params.get("session") || "";
  const unknown = params.get("unknown_session") === "1";
  const scoped = Boolean(session || unknown);
  const rawOffset = Number(params.get("offset") || "0");
  const offset =
    Number.isSafeInteger(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
  const search = params.get("q") || "";
  const status = params.get("status") || "all";
  const filters = new URLSearchParams({ q: search });
  if (kind === "clips" && status !== "all") filters.set("status", status);
  const itemParams = new URLSearchParams(filters);
  itemParams.set("limit", String(LIBRARY_PAGE_SIZE + 1));
  itemParams.set("offset", String(offset));
  if (unknown) itemParams.set("unknown_session", "true");
  else if (session) itemParams.set("session_id", session);
  const query = useApi(`/api/${kind}?${itemParams}`, 5000, scoped);
  const groupParams = new URLSearchParams(filters);
  groupParams.set("kind", kind);
  groupParams.set("limit", String(SESSION_PAGE_SIZE + 1));
  groupParams.set("offset", String(offset));
  function update(next: Record<string, string | null>) {
    const updated = new URLSearchParams(params);
    updated.delete("offset");
    for (const [key, value] of Object.entries(next)) {
      if (value) updated.set(key, value);
      else updated.delete(key);
    }
    setParams(updated);
  }
  return {
    kind,
    session,
    unknown,
    scoped,
    offset,
    search,
    status,
    query,
    groupParams,
    update,
  };
}

export function LibraryPagination({
  offset,
  count,
  size,
  onPage,
}: {
  offset: number;
  count: number;
  size: number;
  onPage: (offset: number) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-3 text-sm">
      <span className="text-muted-foreground">
        第 {Math.floor(offset / size) + 1} 页
      </span>
      <div className="flex gap-2">
        <Button
          variant="outline"
          disabled={offset === 0}
          onClick={() => onPage(Math.max(0, offset - size))}
        >
          上一页
        </Button>
        <Button
          variant="outline"
          disabled={count <= size}
          onClick={() => onPage(offset + size)}
        >
          下一页
        </Button>
      </div>
    </div>
  );
}

export function LibraryBrowser({
  library,
  children,
}: {
  library: ReturnType<typeof useLibraryState>;
  children: ReactNode;
}) {
  const groups = useApi(
    `/api/sessions/history?${library.groupParams}`,
    15000,
    !library.scoped,
  );
  const sessions = rows(groups.data);
  const sessionRow = [...rows(library.query.data), ...sessions].find(
    (item) => String(item.session_id) === library.session,
  );
  const sourceQuery = useApi(
    `/api/sessions/timeline?session_id=${encodeURIComponent(library.session)}&limit=1`,
    false,
    Boolean(library.session) &&
      !library.unknown &&
      library.query.isSuccess &&
      !sessionRow,
  );
  const selected =
    sessionRow ||
    rows(sourceQuery.data).find(
      (row) => String(row.session_id) === library.session,
    );
  const onPage = (offset: number) => library.update({ offset: String(offset) });
  if (library.scoped)
    return (
      <>
        <EditorialBack />
        <div className="flex flex-wrap items-center gap-3">
          <Button
            variant="ghost"
            onClick={() =>
              library.update({ session: null, unknown_session: null })
            }
          >
            ← 返回场次
          </Button>
          <span className="text-sm font-medium">
            {library.unknown ? "未关联场次" : `场次 #${library.session}`}
          </span>
          {selected && !library.unknown && (
            <span className="text-sm text-muted-foreground">
              {sessionSource(selected)}
            </span>
          )}
          {!library.unknown && (
            <Button variant="outline" size="sm" asChild>
              <Link
                state={{ editorialOrigin: "媒资列表" }}
                to={`/sessions?session=${library.session}`}
              >
                场次时间线
              </Link>
            </Button>
          )}
        </div>
        {children}
        <LibraryPagination
          offset={library.offset}
          count={rows(library.query.data).length}
          size={LIBRARY_PAGE_SIZE}
          onPage={onPage}
        />
      </>
    );
  return (
    <QueryState query={groups}>
      <div className="flex justify-end">
        <Refresh refresh={groups.refetch} />
      </div>
      {sessions.length ? (
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {sessions.slice(0, SESSION_PAGE_SIZE).map((session) => (
            <Card key={text(session.session_id, "unassigned")}>
              <CardContent className="space-y-4">
                <h2 className="font-semibold">
                  {text(
                    session.session_title,
                    session.session_id == null
                      ? "未关联场次"
                      : `场次 #${session.session_id}`,
                  )}
                </h2>
                <p className="text-xs text-muted-foreground">
                  {session.session_id == null
                    ? "历史记录缺少场次关联"
                    : `场次 #${session.session_id} · ${sessionSource(session)} · ${time(session.started_at, "GMT+8")}`}
                </p>
                <Badge variant="secondary">
                  {number(session.matching_count)}{" "}
                  {library.kind === "transcripts" ? "段转写" : "个成品"}
                </Badge>
                <Button
                  className="w-full"
                  variant="outline"
                  onClick={() =>
                    library.update({
                      session:
                        session.session_id == null
                          ? null
                          : String(session.session_id),
                      unknown_session: session.session_id == null ? "1" : null,
                    })
                  }
                >
                  查看{library.kind === "transcripts" ? "本场转写" : "本场成品"}
                </Button>
              </CardContent>
            </Card>
          ))}
        </div>
      ) : (
        <Empty
          title={library.search ? "没有匹配的场次" : "暂无可查看的场次"}
          description="录制或导入并处理媒体后，对应内容将在所属场次中显示。"
        />
      )}
      <LibraryPagination
        offset={library.offset}
        count={sessions.length}
        size={SESSION_PAGE_SIZE}
        onPage={onPage}
      />
    </QueryState>
  );
}
