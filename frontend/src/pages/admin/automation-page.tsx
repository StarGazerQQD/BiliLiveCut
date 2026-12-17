import { Link, useSearchParams } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { send, useApi } from "@/api/client";
import { obj, rows, text } from "@/lib/data";
import { labelFor } from "@/components/schema-fields";
import {
  DetailList,
  FormDialog,
  Page,
  QueryState,
  Refresh,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Evidence } from "../review/shared";

export function AutomationPage() {
  const [params, setParams] = useSearchParams();
  const requested = params.get("room") ?? "";
  const room = /^[1-9]\d*$/.test(requested) ? requested : "";
  const dashboard = useApi("/api/dashboard", 30000);
  const rooms = rows(obj(dashboard.data).rooms);
  const learning = useApi(
    `/api/rooms/${room}/threshold-learning`,
    10000,
    !!room,
  );
  const query = useApi("/api/settings", 15000);
  const cache = useQueryClient();
  return (
    <Page
      title="房间与运行设置"
      description="房间自动化开关和阈值在直播间卡片中单独设置；录制与转写的公共默认值在全部参数中配置。"
      actions={<Refresh refresh={query.refetch} />}
    >
      <div className="flex flex-wrap gap-3">
        <Button asChild>
          <Link to="/rooms">管理房间自动化</Link>
        </Button>
        <Button asChild variant="outline">
          <Link to="/settings/performance">性能与硬件占用调节</Link>
        </Button>
        <Button asChild variant="outline">
          <Link to="/settings/configuration">全部参数</Link>
        </Button>
      </div>
      <Card>
        <CardContent className="space-y-4">
          <h2 className="font-semibold">房间阈值自学习</h2>
          <QueryState query={dashboard}>
            <select
              className="native-select"
              aria-label="选择阈值自学习房间"
              value={room}
              onChange={(event) => {
                const next = new URLSearchParams(params);
                if (event.target.value) next.set("room", event.target.value);
                else next.delete("room");
                setParams(next);
              }}
            >
              <option value="">
                {rooms.length ? "选择直播间查看学习记录" : "请先添加直播间"}
              </option>
              {rooms.map((item) => (
                <option key={text(item.id)} value={text(item.id)}>
                  #{text(item.id)} ·{" "}
                  {text(item.uploader_name || item.title || item.source_id)}
                  {item.auto_threshold_enabled ? "" : "（未启用）"}
                </option>
              ))}
            </select>
          </QueryState>
          {room && (
            <QueryState query={learning}>
              <Evidence value={learning.data} />
            </QueryState>
          )}
        </CardContent>
      </Card>
      <QueryState query={query}>
        <Card>
          <CardContent className="space-y-5">
            <h2 className="font-medium">启动端口</h2>
            <p className="text-sm leading-6 text-muted-foreground">
              console 和 Portable
              将它用作前端端口，重启后生效。分别运行前后端时，请同步核对 API
              监听端口与反向代理配置。
            </p>
            <DetailList
              values={Object.entries(obj(query.data))
                .filter(([key]) => /port|restart|upload/.test(key))
                .map(([key, value]) => ({
                  label: labelFor(key),
                  value:
                    typeof value === "boolean"
                      ? value
                        ? "是"
                        : "否"
                      : typeof value === "object"
                        ? JSON.stringify(value)
                        : String(value),
                }))}
            />
            <FormDialog
              id="backend-port"
              title="修改启动端口"
              trigger={<Button variant="outline">设置端口</Button>}
              fields={[
                {
                  name: "web_port",
                  label: "启动端口",
                  type: "number",
                  step: 1,
                  min: 1,
                  max: 65535,
                  required: true,
                },
              ]}
              initial={{ web_port: obj(query.data).web_port || 8000 }}
              onSubmit={async (body) => {
                await send("/api/settings/port", "PATCH", body);
                await cache.invalidateQueries({ queryKey: ["api"] });
              }}
            />
          </CardContent>
        </Card>
      </QueryState>
    </Page>
  );
}

export default AutomationPage;
