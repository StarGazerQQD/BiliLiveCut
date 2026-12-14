import { useQueryClient } from "@tanstack/react-query";
import { CalendarClock, Plus } from "lucide-react";
import { send, useAction, useApi } from "@/api/client";
import { command } from "@/api/command";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
  ConfirmButton,
  Empty,
  FormDialog,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { number, obj, rows, text, time } from "@/lib/data";

export function SchedulesPage() {
  const query = useApi("/api/schedules", 10000);
  const dashboard = useApi("/api/dashboard", 10000);
  const action = useAction();
  const cache = useQueryClient();
  const fields = [
    {
      name: "room_id",
      label: "直播间",
      required: true,
      type: "number" as const,
      options: rows(obj(dashboard.data).rooms).map((room) => ({
        label: text(room.uploader_name || room.title, `房间 #${room.id}`),
        value: number(room.id),
      })),
    },
    {
      name: "scheduled_at",
      label: "开始时间（当前设备时区）",
      required: true,
      type: "datetime-local" as const,
    },
    {
      name: "recurrent",
      label: "重复",
      options: [
        { label: "仅一次", value: "once" },
        { label: "每天", value: "daily" },
        { label: "每周", value: "weekly" },
      ],
    },
  ];
  return (
    <Page
      eyebrow="CAPTURE / SCHEDULES"
      title="录制预约"
      description="把开始时间提前安排好。对应直播间需要开启预约录制，服务也需保持运行。"
      actions={
        <>
          <Refresh refresh={query.refetch} />
          <FormDialog
            id="new-schedule"
            title="添加录制预约"
            trigger={
              <Button>
                <Plus className="size-4" />
                添加预约
              </Button>
            }
            fields={fields}
            initial={{ recurrent: "once" }}
            onSubmit={async (value) => {
              await send("/api/schedules", "POST", {
                room_id: Number(value.room_id),
                scheduled_at: new Date(
                  String(value.scheduled_at),
                ).toISOString(),
                recurrent: value.recurrent === "once" ? "" : value.recurrent,
              });
              await cache.invalidateQueries({ queryKey: ["api"] });
            }}
            submit="创建预约"
          />
        </>
      }
    >
      <QueryState query={query}>
        {rows(query.data).length ? (
          <div className="grid gap-4 md:grid-cols-2">
            {rows(query.data).map((schedule) => (
              <Card key={text(schedule.id)} className="gap-0 py-0 shadow-none">
                <CardContent className="p-5">
                  <div className="flex items-center gap-3">
                    <CalendarClock className="size-5 text-primary" />
                    <div className="flex-1">
                      <h2 className="text-sm font-semibold">
                        {text(
                          schedule.room_title || schedule.uploader_name,
                          `房间 #${schedule.room_id}`,
                        )}
                      </h2>
                      <p className="mt-2 text-xs text-muted-foreground">
                        {time(schedule.scheduled_at)}
                      </p>
                    </div>
                    <Status value={schedule.enabled ? "enabled" : "disabled"} />
                  </div>
                  <div className="mt-5 flex flex-wrap items-center gap-2 border-t pt-4">
                    <Badge variant="secondary">
                      {schedule.recurrent === "daily"
                        ? "每天"
                        : schedule.recurrent === "weekly"
                          ? "每周"
                          : "仅一次"}
                    </Badge>
                    {schedule.triggered ? (
                      <span className="text-xs text-muted-foreground">
                        已触发
                      </span>
                    ) : null}
                    <Button
                      size="sm"
                      variant="outline"
                      className="ml-auto"
                      disabled={action.isPending}
                      onClick={() =>
                        action.mutate(
                          command("/api/schedules/{schedule_id}", "patch", {
                            path: { schedule_id: Number(schedule.id) },
                            query: { enabled: !schedule.enabled },
                          }),
                        )
                      }
                    >
                      {schedule.enabled ? "停用" : "启用"}
                    </Button>
                    <ConfirmButton
                      destructive
                      title="删除预约？"
                      description="已开始的录制不会因此被停止。"
                      onConfirm={() =>
                        action.mutateAsync({
                          path: `/api/schedules/${schedule.id}`,
                          method: "DELETE",
                        })
                      }
                    >
                      删除
                    </ConfirmButton>
                  </div>
                </CardContent>
              </Card>
            ))}
          </div>
        ) : (
          <Empty
            title="还没有录制预约"
            description="添加一个开始时间，让工作台按计划守候直播。"
          />
        )}
      </QueryState>
    </Page>
  );
}

export default SchedulesPage;
