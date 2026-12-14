import { useSearchParams } from "react-router";
import { Download } from "lucide-react";
import { toast } from "sonner";
import { useApi } from "@/api/client";
import { SourceLocationButton } from "@/components/source-location";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
  DetailList,
  Empty,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { number, obj, rows, sessionSource, text, time } from "@/lib/data";
import { download, LibraryPagination, SESSION_PAGE_SIZE } from "./shared";

export function DanmakuPage() {
  const [params, setParams] = useSearchParams();
  const session = params.get("session") || "";
  const rawOffset = Number(params.get("offset") || "0");
  const offset =
    Number.isSafeInteger(rawOffset) && rawOffset >= 0 ? rawOffset : 0;
  const filters = new URLSearchParams({
    limit: "200",
    session_limit: String(SESSION_PAGE_SIZE),
    session_offset: String(session ? 0 : offset),
  });
  if (session) filters.set("session_id", session);
  const query = useApi(`/api/danmaku?${filters}`);
  const data = obj(query.data);
  function update(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next);
  }
  return (
    <Page
      eyebrow="ANALYZE / AUDIENCE"
      title="弹幕热度"
      description="把观众的实时反应放回内容上下文。无法采集与真实的零事件会分别显示。"
      actions={<Refresh refresh={query.refetch} />}
    >
      {session && (
        <Button variant="ghost" onClick={() => update("session", "")}>
          ← 返回全部场次
        </Button>
      )}
      <QueryState query={query}>
        <p className="text-sm text-muted-foreground">
          {session ? `场次 #${session}` : "全部场次"} · {text(data.total, "0")}{" "}
          条事件
        </p>
        <div className="grid gap-4 md:grid-cols-3">
          {rows(data.sessions).map((entry) => (
            <Card
              key={text(entry.session_id)}
              className="gap-0 py-0 shadow-none"
            >
              <CardContent className="space-y-4 p-5">
                <div className="flex justify-between">
                  <h2 className="text-sm font-semibold">
                    场次 #{text(entry.session_id)}
                  </h2>
                  <Status value={obj(entry.evidence).state || "unavailable"} />
                </div>
                <p className="text-sm text-muted-foreground">
                  {sessionSource(entry)}
                  {entry.session_title ? ` · ${text(entry.session_title)}` : ""}
                </p>
                <DetailList
                  values={[
                    {
                      label: "事件数量",
                      value:
                        entry.count === null ? "不可用" : text(entry.count),
                    },
                    {
                      label: "加权热度",
                      value:
                        entry.intensity === null
                          ? "不可用"
                          : text(entry.intensity),
                    },
                  ]}
                />
                {!session && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => update("session", text(entry.session_id))}
                  >
                    查看本场弹幕
                  </Button>
                )}
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    void download(
                      `/api/sessions/${entry.session_id}/danmaku-archive`,
                      `danmaku-${entry.session_id}.jsonl`,
                    ).catch((error: Error) => toast.error(error.message))
                  }
                >
                  <Download className="size-3" />
                  导出弹幕归档
                </Button>
              </CardContent>
            </Card>
          ))}
        </div>
        {!session && (
          <LibraryPagination
            offset={offset}
            count={
              obj(data.session_pagination).has_more ? SESSION_PAGE_SIZE + 1 : 0
            }
            size={SESSION_PAGE_SIZE}
            onPage={(value) => update("offset", String(value))}
          />
        )}
        {rows(data.recent).length ? (
          <Card className="gap-0 py-0 shadow-none">
            <CardContent className="divide-y px-5">
              {rows(data.recent).map((entry, index) => (
                <div
                  key={text(entry.id, String(index))}
                  className="flex flex-wrap items-center gap-4 py-3 text-sm"
                >
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {time(entry.ts)}
                  </span>
                  <span className="max-w-32 truncate font-medium text-primary">
                    {text(entry.user, "观众")}
                  </span>
                  <p className="min-w-0 flex-1 break-words">
                    {text(entry.content)}
                  </p>
                  <Badge variant="outline">
                    {entry.type === "superchat" && number(entry.id) > 0
                      ? `醒目留言 #${number(entry.id)}`
                      : text(entry.type, "弹幕")}
                  </Badge>
                  {entry.source_location !== undefined && (
                    <SourceLocationButton value={entry.source_location} />
                  )}
                </div>
              ))}
            </CardContent>
          </Card>
        ) : (
          <Empty
            title="暂时没有弹幕事件"
            description={
              data.available
                ? "当前采集窗口内还没有事件。"
                : "当前来源没有可用的弹幕采集证据；这不等同于观众互动为零。"
            }
          />
        )}
      </QueryState>
    </Page>
  );
}

export default DanmakuPage;
