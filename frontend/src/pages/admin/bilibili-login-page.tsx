import { useEffect, useState } from "react";
import { Link } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { QrCode, ShieldCheck } from "lucide-react";
import { useAction, useApi, type Row } from "@/api/client";
import { useAuth } from "@/api/auth";
import { obj, text } from "@/lib/data";
import {
  ConfirmButton,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { SetupPanel } from "./shared";

const qrLabels: Record<string, string> = {
  idle: "准备好后申请二维码",
  starting: "正在申请二维码",
  scan: "等待扫描二维码",
  confirm: "已扫描，请在手机端确认",
  committing: "正在保存登录状态",
  validating: "正在验证凭据",
  done: "已登录成功",
  timeout: "二维码已过期",
  cancelled: "扫码已取消",
  error: "登录失败",
};

export function BilibiliLoginPage({
  embedded = false,
}: { embedded?: boolean } = {}) {
  const cookie = useApi("/api/cookie-status", 10000);
  const current = useApi<Row>("/api/login/qrcode", false);
  const [task, setTask] = useState<Row | null>(null);
  const [browser, setBrowser] = useState<number | null>(null);
  const [browserOutcome, setBrowserOutcome] = useState("");
  const cache = useQueryClient();
  const action = useAction();
  const auth = useAuth();
  const active = task ?? current.data;
  const id = text(active?.task_id, "");
  const status = text(active?.status, "idle");
  const running = [
    "starting",
    "scan",
    "confirm",
    "validating",
    "committing",
  ].includes(status);
  const poll = useApi<Row>(`/api/login/qrcode/${id}`, 2000, !!id && running);
  const browserPoll = useApi<Row>(
    `/api/login/status?task_id=${browser}`,
    2000,
    browser !== null,
  );
  useEffect(() => {
    if (poll.data) {
      setTask(poll.data);
      if (poll.data.status === "done")
        void cache.invalidateQueries({
          queryKey: ["api", "/api/cookie-status"],
        });
    }
  }, [poll.data, cache]);
  useEffect(() => {
    if (browserPoll.data?.status === "done") {
      setBrowser(null);
      setBrowserOutcome("浏览器登录成功");
      void cache.invalidateQueries({ queryKey: ["api", "/api/cookie-status"] });
    } else if (
      browserPoll.data?.error ||
      browserPoll.data?.status === "not_found"
    ) {
      setBrowserOutcome(
        text(browserPoll.data.error, "浏览器登录任务已结束或不存在"),
      );
      setBrowser(null);
    }
  }, [browserPoll.data, cache]);
  const info = obj(cookie.data);
  const Frame = embedded ? SetupPanel : Page;
  return (
    <Frame
      title="Bilibili 账号"
      description="推荐直接在网页扫码，服务器无需桌面。登录凭据只在后端保存。"
      actions={<Refresh refresh={cookie.refetch} />}
    >
      <QueryState query={cookie}>
        <div className="grid gap-5 xl:grid-cols-[1fr_1.1fr]">
          <Card>
            <CardContent className="space-y-5">
              <div className="flex items-center gap-3">
                <ShieldCheck className="size-5 text-primary" />
                <h2 className="font-semibold">账号状态</h2>
                <Status value={info.has_cookie ? "success" : "unavailable"} />
              </div>
              <p className="text-sm text-muted-foreground">
                {info.has_cookie
                  ? `已保存登录凭据 · UID: ${text(info.uid, "待校验")}`
                  : text(info.hint, "尚未保存登录凭据")}
              </p>
              {!embedded && (
                <>
                  <ConfirmButton
                    destructive
                    title="清除登录凭据？"
                    description="后续取流与投稿将使用未登录状态。"
                    onConfirm={() =>
                      action.mutateAsync({ path: "/api/login/clear" })
                    }
                  >
                    清除 Cookie
                  </ConfirmButton>
                  <div className="space-y-4 border-t pt-5">
                    <h3 className="text-sm font-medium">其他登录方式</h3>
                    <Button
                      variant="outline"
                      disabled={action.isPending || browser !== null}
                      onClick={() =>
                        void action
                          .mutateAsync({ path: "/api/login" })
                          .then((result) =>
                            setBrowser(Number(obj(result).task_id)),
                          )
                          .catch(() => {})
                      }
                    >
                      在服务器打开浏览器登录
                    </Button>
                    {browserOutcome && (
                      <p
                        role="status"
                        className="text-sm text-muted-foreground"
                      >
                        {browserOutcome}
                      </p>
                    )}
                    {browser !== null && (
                      <p
                        role="status"
                        className="text-sm text-muted-foreground"
                      >
                        {text(
                          browserPoll.data?.error || browserPoll.data?.status,
                          "等待浏览器启动",
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => setBrowser(null)}
                        >
                          停止查看
                        </Button>
                      </p>
                    )}
                    <p className="text-xs leading-6 text-muted-foreground">
                      浏览器方式需要服务器具备桌面环境。手动 Cookie 可在
                      <Link
                        to="/settings/configuration?q=bilibili_cookie"
                        className="text-primary underline"
                      >
                        全部参数
                      </Link>
                      中配置。
                    </p>
                  </div>
                </>
              )}
            </CardContent>
          </Card>
          <Card>
            <CardContent className="flex min-h-96 flex-col items-center justify-center gap-5 p-8">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <QrCode className="size-4 text-primary" />
                网页扫码登录
              </div>
              {typeof active?.qrcode === "string" &&
              active.qrcode.startsWith("data:image/svg+xml;base64,") ? (
                <img
                  alt="Bilibili 登录二维码"
                  width={216}
                  height={216}
                  src={active.qrcode}
                  className="rounded-2xl border bg-white p-4"
                />
              ) : (
                <div className="grid size-52 place-items-center rounded-2xl border border-dashed bg-muted/40">
                  <QrCode className="size-16 text-muted-foreground/30" />
                </div>
              )}
              <p role="status" className="text-sm font-medium">
                {qrLabels[status] || status}
              </p>
              {active?.error ? (
                <p
                  role="alert"
                  className="text-center text-sm text-destructive"
                >
                  {text(active.error)}
                </p>
              ) : null}
              {poll.isError && (
                <p className="text-sm text-destructive">
                  状态读取失败，任务仍保留。
                  <Button variant="link" onClick={() => void poll.refetch()}>
                    重试读取
                  </Button>
                </p>
              )}
              <div className="flex gap-3">
                <Button
                  disabled={!auth.authenticated || action.isPending || running}
                  onClick={() =>
                    void action
                      .mutateAsync({ path: "/api/login/qrcode" })
                      .then((value) => setTask(obj(value)))
                      .catch(() => {})
                  }
                >
                  {status === "idle" ? "申请二维码" : "重新申请"}
                </Button>
                {running && (
                  <Button
                    variant="outline"
                    disabled={action.isPending}
                    onClick={() =>
                      void action
                        .mutateAsync({ path: `/api/login/qrcode/${id}/cancel` })
                        .then((value) => setTask(obj(value)))
                        .catch(() => {})
                    }
                  >
                    取消扫码
                  </Button>
                )}
              </div>
              <p className="text-xs text-muted-foreground">
                二维码过期后手动刷新，不会自动创建新任务。
              </p>
            </CardContent>
          </Card>
        </div>
      </QueryState>
    </Frame>
  );
}

export default BilibiliLoginPage;
