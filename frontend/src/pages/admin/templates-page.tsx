import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { toast } from "sonner";
import { api, send, useAction, useApi, type Row } from "@/api/client";
import { obj, rows, text } from "@/lib/data";
import { clearDraft } from "@/lib/drafts";
import { labelFor } from "@/components/schema-fields";
import {
  ConfirmButton,
  DetailList,
  Empty,
  FormDialog,
  Page,
  QueryState,
  type FieldSpec,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { download } from "../library/shared";

const fractionalTemplateFields = new Set([
  "angle",
  "outline",
  "shadow",
  "intro_duration_s",
  "outro_duration_s",
]);

function subtitleOptions(key: string): FieldSpec["options"] {
  if (["bold", "italic", "underline", "strikeout"].includes(key))
    return [
      { value: 0, label: "关闭" },
      { value: -1, label: "开启" },
    ];
  if (key === "border_style")
    return [
      { value: 1, label: "描边与阴影" },
      { value: 3, label: "不透明底框" },
    ];
  if (key === "alignment")
    return [
      "左下",
      "正下",
      "右下",
      "左中",
      "居中",
      "右中",
      "左上",
      "正上",
      "右上",
    ].map((label, index) => ({ value: index + 1, label }));
}

export function TemplatesPage({ intro = false }: { intro?: boolean }) {
  const path = intro ? "/api/intro-templates" : "/api/templates";
  const query = useApi(path, false);
  const action = useAction();
  const [selected, setSelected] = useState<number | null>(null);
  const detail = useApi<Row>(`${path}/${selected}`, false, selected !== null);
  const cache = useQueryClient();
  async function removeTemplate(id: number) {
    const target = `${path}/${id}`;
    await send(target, "DELETE");
    setSelected((current) => (current === id ? null : current));
    clearDraft(`template-${intro}-${id}`);
    cache.removeQueries({ queryKey: ["api", target], exact: true });
    await cache.invalidateQueries({ queryKey: ["api", path], exact: true });
    toast.success("模板已删除");
  }
  const fields: FieldSpec[] = Object.entries(detail.data || {})
    .filter(([key]) => !["id", "created_at", "updated_at"].includes(key))
    .map(([key, value]) => ({
      name: key,
      label: labelFor(key),
      options: intro ? undefined : subtitleOptions(key),
      step:
        typeof value === "number" && !fractionalTemplateFields.has(key)
          ? 1
          : undefined,
      type:
        typeof value === "boolean"
          ? "boolean"
          : typeof value === "number"
            ? "number"
            : key.endsWith("_text") || key === "description"
              ? "textarea"
              : "text",
      required:
        key === "name" ||
        (typeof value === "number" && (intro || !subtitleOptions(key))),
    }));
  return (
    <Page
      title={intro ? "片头与片尾" : "字幕模板"}
      description={
        intro
          ? "为切片添加可复用的开场与收尾。文字支持后端提供的变量替换。"
          : "管理 ASS 字幕样式，支持完整字体、颜色、边距与显示时间参数。"
      }
      actions={
        <>
          <Button
            disabled={action.isPending}
            onClick={() =>
              void action
                .mutateAsync({ path })
                .then((result) => setSelected(Number(obj(result).id)))
                .catch(() => {})
            }
          >
            <Plus className="size-4" />
            新建模板
          </Button>
          {!intro && (
            <label className="inline-flex cursor-pointer items-center rounded-md border bg-card px-4 py-2 text-sm">
              导入 ASS
              <input
                type="file"
                accept=".ass"
                className="sr-only"
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (!file) return;
                  if (file.size > 1048576) {
                    toast.error("ASS 文件不能超过 1 MiB");
                    return;
                  }
                  const form = new FormData();
                  form.append("file", file);
                  void api("/api/templates/import/ass", {
                    method: "POST",
                    body: form,
                  })
                    .then(() => cache.invalidateQueries({ queryKey: ["api"] }))
                    .catch((error: Error) => toast.error(error.message));
                }}
              />
            </label>
          )}
        </>
      }
    >
      <QueryState query={query}>
        {rows(query.data).length ? (
          <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            {rows(query.data).map((template) => (
              <Card key={text(template.id)}>
                <CardContent className="space-y-4">
                  <div className="template-preview">
                    <p
                      style={{
                        fontFamily: text(
                          template.font_name || template.intro_font_name,
                          "sans-serif",
                        ),
                      }}
                    >
                      {intro
                        ? text(template.intro_text, "精彩即将开始")
                        : "每一个片刻，都值得被看见"}
                    </p>
                  </div>
                  <h2 className="font-semibold">{text(template.name)}</h2>
                  {template.is_default ? <Badge>默认模板</Badge> : null}
                  <p className="text-xs text-muted-foreground">
                    {text(
                      template.description || template.font_name,
                      "自定义片头 / 片尾",
                    )}
                  </p>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => setSelected(Number(template.id))}
                    >
                      查看与编辑
                    </Button>
                    {!intro && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() =>
                          void download(
                            `${path}/${template.id}/export`,
                            `subtitle-${template.id}.ass`,
                          ).catch((error: Error) => toast.error(error.message))
                        }
                      >
                        导出 ASS
                      </Button>
                    )}
                    <ConfirmButton
                      title="删除模板？"
                      description="已有成品不会改变，后续渲染请重新选择模板。"
                      destructive
                      onConfirm={() => removeTemplate(Number(template.id))}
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
            title="还没有模板"
            description="创建一个模板，为后续切片保持一致的视觉风格。"
          />
        )}
      </QueryState>
      {selected !== null && (
        <Card>
          <CardContent className="space-y-4">
            <h2 className="font-semibold">模板 #{selected}</h2>
            <QueryState query={detail}>
              <FormDialog
                key={selected}
                id={`template-${intro}-${selected}`}
                title="编辑模板全部参数"
                trigger={<Button>编辑全部参数</Button>}
                fields={fields}
                initial={detail.data}
                onSubmit={async (body) => {
                  await send(`${path}/${selected}`, "PUT", body);
                  await cache.invalidateQueries({ queryKey: ["api"] });
                }}
              />
              <DetailList
                values={fields.map((field) => ({
                  label: field.label,
                  value: String(detail.data?.[field.name] ?? ""),
                }))}
              />
            </QueryState>
            <Button variant="ghost" onClick={() => setSelected(null)}>
              收起详情
            </Button>
          </CardContent>
        </Card>
      )}
    </Page>
  );
}

export default TemplatesPage;
