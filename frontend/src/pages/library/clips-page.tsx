import { useState } from "react";
import { Link } from "react-router";
import { Check, Download, Send } from "lucide-react";
import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";
import { useAction } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ConfirmButton,
  Empty,
  FormDialog,
  Page,
  QueryState,
  Refresh,
  Status,
} from "@/components/workbench";
import { duration, obj, rows, text, title } from "@/lib/data";
import {
  download,
  LIBRARY_PAGE_SIZE,
  LibraryBrowser,
  useLibraryState,
} from "./shared";

export function ClipsPage() {
  const [folder, setFolder] = useState<string | null>(null);
  const library = useLibraryState("clips");
  const { query, search, status: filter } = library;
  const action = useAction();
  const clips = rows(query.data).slice(0, LIBRARY_PAGE_SIZE);
  return (
    <Page
      eyebrow="PRODUCE / LIBRARY"
      title="成品切片"
      description="预览已经生成的视频，核对字幕、封面和文案，再决定发布方式。"
      actions={
        <>
          {library.scoped && <Refresh refresh={query.refetch} />}
          <Button
            variant="outline"
            disabled={action.isPending}
            onClick={() =>
              void action
                .mutateAsync({
                  path: `/api/open-clips-dir${library.unknown ? "?unknown_session=true" : library.session ? `?session_id=${encodeURIComponent(library.session)}` : ""}`,
                  success: "已读取服务端成品目录",
                })
                .then((result) => setFolder(text(obj(result).clips_dir)))
                .catch(() => {})
            }
          >
            打开成品目录
          </Button>
        </>
      }
    >
      <div className="flex flex-wrap gap-3">
        <Input
          className="max-w-sm bg-card"
          placeholder="搜索成品标题或简介…"
          value={search}
          onChange={(event) => library.update({ q: event.target.value })}
        />
        <select
          aria-label="成品状态"
          className="native-select w-36"
          value={filter}
          onChange={(event) => library.update({ status: event.target.value })}
        >
          <option value="all">全部状态</option>
          <option value="generated">已生成</option>
          <option value="ready">待发布</option>
          <option value="published">已发布</option>
          <option value="reviewing">审核中</option>
        </select>
      </div>
      <LibraryBrowser library={library}>
        <QueryState query={query}>
          {clips.length ? (
            <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-3">
              {clips.map((clip) => (
                <Card
                  key={text(clip.id)}
                  className="gap-0 overflow-hidden py-0 shadow-none"
                >
                  <video
                    controls
                    preload="none"
                    className="aspect-video w-full bg-slate-950"
                    poster={`/api/clips/${clip.id}/cover`}
                    src={`/api/clips/${clip.id}/video`}
                  />
                  <CardContent className="space-y-4 p-5">
                    <div className="flex items-start justify-between gap-3">
                      <h2 className="line-clamp-2 text-sm leading-6 font-semibold">
                        {title(clip)}
                      </h2>
                      <Status value={clip.status} />
                    </div>
                    <p className="line-clamp-3 text-xs leading-6 text-muted-foreground">
                      {text(clip.description, "暂无简介")}
                    </p>
                    <div className="flex flex-wrap gap-1.5">
                      {Array.isArray(clip.tags)
                        ? clip.tags.map((tag) => (
                            <Badge
                              key={String(tag)}
                              variant="secondary"
                              className="text-[10px]"
                            >
                              #{text(tag)}
                            </Badge>
                          ))
                        : null}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      {duration(clip.duration_s)} ·{" "}
                      {clip.display_number == null
                        ? "未关联场次"
                        : `本场成品 #${clip.display_number}`}
                    </p>
                    <div className="flex flex-wrap gap-2 border-t pt-4">
                      {clip.status !== "published" &&
                        clip.status !== "rejected" && (
                          <>
                            <ConfirmButton
                              title="发布这个切片？"
                              description="上传关闭时标记就绪并导出清单；已启用上传时会执行投稿。请先核对成品与当前上传设置。"
                              disabled={action.isPending}
                              onConfirm={() =>
                                action.mutateAsync({
                                  path: `/api/clips/${clip.id}/publish`,
                                  success:
                                    "发布请求已处理，请到上传页面核对结果",
                                })
                              }
                            >
                              <Check className="size-3" />
                              发布 / 标记就绪
                            </ConfirmButton>
                            <ConfirmButton
                              title="将切片加入上传队列？"
                              description="服务端将按上传开关、频率及素材校验决定是否执行。平台结果未知时请先核对投稿记录。"
                              onConfirm={() =>
                                action.mutateAsync({
                                  path: `/api/clips/${clip.id}/enqueue`,
                                  success: "上传作业已提交",
                                })
                              }
                            >
                              <Send className="size-3" />
                              上传
                            </ConfirmButton>
                          </>
                        )}
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() =>
                          void download(
                            `/api/clips/${clip.id}/video`,
                            `session_${text(clip.session_id, "unassigned")}_clip_${text(clip.display_number, "unknown")}_${clip.id}.mp4`,
                          ).catch((error: Error) => toast.error(error.message))
                        }
                      >
                        <Download className="size-3" />
                        下载
                      </Button>
                      {clip.status !== "published" &&
                        clip.status !== "rejected" && (
                          <>
                            <ConfirmButton
                              destructive
                              title="拒绝这个成品？"
                              description="将成品标记为拒绝。"
                              onConfirm={() =>
                                action.mutateAsync({
                                  path: `/api/clips/${clip.id}/reject`,
                                })
                              }
                            >
                              拒绝
                            </ConfirmButton>
                            <FormDialog
                              id={`manual-upload-${clip.id}`}
                              title="确认手动投稿结果"
                              description="请等上传作业结束并核对平台结果。确认远程投稿时必须填写稿件号。"
                              trigger={
                                <Button size="sm" variant="ghost">
                                  已手动投稿
                                </Button>
                              }
                              fields={[
                                { name: "platform", label: "投稿平台" },
                                {
                                  name: "submission_id",
                                  label: "稿件号（如 BV 号）",
                                },
                                { name: "published_url", label: "已发布链接" },
                              ]}
                              onSubmit={(body) =>
                                action.mutateAsync({
                                  path: `/api/clips/${clip.id}/confirm-manual-upload?${new URLSearchParams(Object.entries(body).map(([key, value]) => [key, String(value)]))}`,
                                })
                              }
                              submit="确认投稿结果"
                            />
                          </>
                        )}
                    </div>
                  </CardContent>
                </Card>
              ))}
            </div>
          ) : (
            <Empty
              title="成品库还是空的"
              description="在人工审片中确认候选并渲染，生成的视频会出现在这里。"
              action={
                <Button asChild>
                  <Link to="/review">前往人工审片</Link>
                </Button>
              }
            />
          )}
        </QueryState>
      </LibraryBrowser>
      <Dialog
        open={folder !== null}
        onOpenChange={(next) => {
          if (!next) setFolder(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>服务端成品目录</DialogTitle>
            <DialogDescription>
              仅本机访问时会尝试打开文件管理器。远程或容器环境可复制下方路径。
            </DialogDescription>
          </DialogHeader>
          <p className="break-all rounded-xl bg-muted p-4 font-mono text-xs">
            {folder}
          </p>
          <Button
            variant="outline"
            onClick={() =>
              void copyText(folder || "")
                .then(() => toast.success("路径已复制"))
                .catch(() => toast.error("无法访问剪贴板，请手动复制路径"))
            }
          >
            复制目录路径
          </Button>
        </DialogContent>
      </Dialog>
    </Page>
  );
}

export default ClipsPage;
