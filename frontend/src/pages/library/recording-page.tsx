import { Link } from "react-router";
import { Radio } from "lucide-react";
import { useAction, useApi } from "@/api/client";
import { command } from "@/api/command";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  ConfirmButton,
  Empty,
  Page,
  QueryState,
  Refresh,
  Stat,
  Status,
} from "@/components/workbench";
import { number, obj, rows, sessionSource, text, time } from "@/lib/data";

export function RecordingPage() {
  const progress = useApi("/api/progress");
  const query = useApi("/api/recording");
  const action = useAction();
  const sessions = rows(query.data);
  return (
    <Page
      eyebrow="CAPTURE / SESSIONS"
      title="录制状态"
      description="查看每场录制的真实状态。启动请求被接受后，仍需确认媒体持续写入。"
      actions={
        <>
          <Refresh refresh={query.refetch} busy={query.isFetching} />
          <Button asChild variant="outline">
            <Link to="/schedules">录制预约</Link>
          </Button>
        </>
      }
    >
      <QueryState query={progress}>
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <Stat
            label="媒体分段"
            value={number(obj(progress.data).total_segments)}
          />
          <Stat label="等待转写" value={number(obj(progress.data).recorded)} />
          <Stat
            label="等待分析"
            value={number(obj(progress.data).transcribed)}
          />
          <Stat
            label="已完成评分"
            value={number(obj(progress.data).scored)}
            hint={`完成比例 ${number(obj(progress.data).progress_pct)}%`}
          />
        </div>
      </QueryState>
      <QueryState query={query}>
        {sessions.length ? (
          <div className="space-y-4">
            {sessions.map((session) => (
              <Card key={text(session.id)} className="gap-0 py-0 shadow-none">
                <CardContent className="p-5">
                  <div className="flex flex-wrap items-start gap-4">
                    <span className="grid size-11 place-items-center rounded-xl bg-primary/8 text-primary">
                      <Radio className="size-5" />
                    </span>
                    <div className="min-w-0 flex-1">
                      <h2 className="text-sm font-semibold">
                        {text(session.session_title, `录制会话 #${session.id}`)}
                      </h2>
                      <p className="mt-2 text-xs text-muted-foreground">
                        会话 #{text(session.id)} · {sessionSource(session)} ·{" "}
                        {time(session.started_at)}
                        {session.ended_at ? ` → ${time(session.ended_at)}` : ""}
                      </p>
                    </div>
                    <Status value={session.status} />
                    <Button size="sm" variant="outline" asChild>
                      <Link
                        state={{ editorialOrigin: "媒资列表" }}
                        to={`/sessions?session=${session.id}`}
                      >
                        场次时间线
                      </Link>
                    </Button>
                    {["recording", "reconnecting", "starting"].includes(
                      String(session.status),
                    ) && (
                      <ConfirmButton
                        title="停止本场录制？"
                        disabled={
                          !Number.isSafeInteger(session.room_db_id) ||
                          Number(session.room_db_id) <= 0
                        }
                        description="保留已录制的媒体与后续分析任务。"
                        onConfirm={() =>
                          action.mutateAsync({
                            ...command("/api/rooms/{db_id}/stop", "post", {
                              path: { db_id: Number(session.room_db_id) },
                              body: { mode: "graceful", cancel_pending: false },
                            }),
                            success: "停止请求已提交",
                          })
                        }
                      >
                        停止录制
                      </ConfirmButton>
                    )}
                  </div>
                  <div className="mt-5 grid gap-4 border-t pt-4 text-xs sm:grid-cols-4">
                    <span className="text-muted-foreground">
                      来源{" "}
                      <b className="ml-2 font-medium text-foreground">
                        {text(session.platform, "平台未知")}
                      </b>
                    </span>
                    <span className="text-muted-foreground">
                      分段{" "}
                      <b className="ml-2 font-medium text-foreground">
                        {text(
                          session.segments ??
                            session.segment_count ??
                            session.total_segments,
                          "0",
                        )}
                      </b>
                    </span>
                    <span className="text-muted-foreground">
                      重连{" "}
                      <b className="ml-2 font-medium text-foreground">
                        {number(session.reconnect_count)}
                      </b>
                    </span>
                    <span className="text-muted-foreground">
                      结束{" "}
                      <b className="ml-2 font-medium text-foreground">
                        {["stopped", "interrupted", "error"].includes(
                          String(session.status),
                        )
                          ? "已结束"
                          : "进行中"}
                      </b>
                    </span>
                  </div>
                  {session.error_message ? (
                    <p role="alert" className="error-panel mt-4 text-sm">
                      {text(session.error_message)}
                    </p>
                  ) : null}
                </CardContent>
              </Card>
            ))}
          </div>
        ) : (
          <Empty
            title="还没有录制会话"
            description="从直播间开始一段录制，或导入已有视频。"
            action={
              <Button asChild>
                <Link to="/rooms">管理直播间</Link>
              </Button>
            }
          />
        )}
      </QueryState>
    </Page>
  );
}

export default RecordingPage;
