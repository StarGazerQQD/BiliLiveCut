import { Link, useParams } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { send, useAction, useApi } from "@/api/client";
import { obj, rows, text } from "@/lib/data";
import {
  DetailList,
  Empty,
  FormDialog,
  Page,
  QueryState,
  Status,
  type FieldSpec,
} from "@/components/workbench";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";

export function PluginsPage() {
  const query = useApi("/api/plugins", false);
  const action = useAction();
  return (
    <Page
      title="插件中心"
      description="插件在服务端运行。启用前请确认来源，插件异常会在卡片中显示。"
      actions={
        <Button
          variant="outline"
          disabled={action.isPending}
          onClick={() => action.mutate({ path: "/api/plugins/refresh" })}
        >
          重新扫描
        </Button>
      }
    >
      <QueryState query={query}>
        {rows(obj(query.data).scan_errors).map((failure, index) => (
          <p className="error-panel break-all" role="alert" key={index}>
            插件扫描失败 · {text(failure.directory)} · {text(failure.error)}
          </p>
        ))}
        {rows(obj(query.data).plugins).length ? (
          <div className="grid gap-4 md:grid-cols-2">
            {rows(obj(query.data).plugins).map((plugin) => (
              <Card key={text(plugin.id)}>
                <CardContent className="space-y-4">
                  <div className="flex justify-between">
                    <h2 className="font-semibold">
                      {text(plugin.name || plugin.id)}
                    </h2>
                    <Status value={plugin.enabled ? "enabled" : "disabled"} />
                  </div>
                  <p className="text-sm leading-6 text-muted-foreground">
                    {text(plugin.description, "暂无描述")}
                  </p>
                  <div className="flex gap-2">
                    <Badge variant="secondary">{text(plugin.version)}</Badge>
                    {Array.isArray(plugin.capabilities)
                      ? plugin.capabilities.map((cap) => (
                          <Badge variant="outline" key={String(cap)}>
                            {text(cap)}
                          </Badge>
                        ))
                      : null}
                  </div>
                  {plugin.error ? (
                    <p className="error-panel text-xs">{text(plugin.error)}</p>
                  ) : null}
                  <div className="flex gap-2">
                    <Button
                      variant="outline"
                      disabled={action.isPending}
                      onClick={() =>
                        action.mutate({
                          path: `/api/plugins/${encodeURIComponent(text(plugin.id))}`,
                          method: "PATCH",
                          body: { enabled: !plugin.enabled },
                        })
                      }
                    >
                      {plugin.enabled ? "停用" : "启用"}
                    </Button>
                    {Boolean(
                      plugin.enabled &&
                      plugin.loaded &&
                      (plugin.has_settings ?? plugin.settings_page),
                    ) && (
                      <Button asChild variant="ghost">
                        <Link
                          to={`/plugins/${encodeURIComponent(text(plugin.id))}/settings`}
                        >
                          插件设置
                        </Link>
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            ))}
          </div>
        ) : (
          <Empty
            title="没有发现插件"
            description="将插件放入后端插件目录，然后重新扫描。"
          />
        )}
      </QueryState>
    </Page>
  );
}

export function PluginSettingsPage() {
  const { id = "" } = useParams();
  const path = `/api/plugins/${encodeURIComponent(id)}/settings`;
  const query = useApi(path, false);
  const cache = useQueryClient();
  const fields = rows(obj(query.data).fields);
  const specs: FieldSpec[] = fields.map((field) => ({
    name: text(field.key),
    label: text(field.label || field.title, text(field.key)),
    type:
      field.kind === "password"
        ? "password"
        : field.kind === "boolean"
          ? "boolean"
          : field.kind === "number" || field.kind === "integer"
            ? "number"
            : field.kind === "textarea"
              ? "textarea"
              : "text",
    description:
      field.kind === "password" && field.configured
        ? `${text(field.description, "")} 已配置，留空保留。`
        : text(field.description, ""),
    required:
      !!field.required && !(field.kind === "password" && field.configured),
    allowSecretClear:
      field.kind === "password" && !!field.configured && !field.required,
    step: field.kind === "integer" ? 1 : undefined,
    clearOnEmpty:
      !field.required && (field.kind === "number" || field.kind === "integer"),
    min: typeof field.minimum === "number" ? field.minimum : undefined,
    max: typeof field.maximum === "number" ? field.maximum : undefined,
    options:
      field.kind === "select" &&
      Array.isArray(field.choices) &&
      field.choices.length
        ? field.choices.map((option) =>
            typeof option === "object"
              ? {
                  label: text(obj(option).label),
                  value: text(obj(option).value),
                }
              : { label: text(option), value: text(option) },
          )
        : undefined,
  }));
  return (
    <Page
      title={`${text(obj(obj(query.data).plugin).name, id)} · 插件设置`}
      description="敏感字段留空保留原值。字段由插件声明并由后端校验。"
    >
      <QueryState query={query}>
        <Card>
          <CardContent>
            <FormDialog
              id={`plugin-${id}`}
              title="编辑插件设置"
              trigger={<Button>编辑设置</Button>}
              fields={specs}
              initial={Object.fromEntries(
                fields.map((field) => [
                  text(field.key),
                  field.kind === "password" ? "" : field.value,
                ]),
              )}
              onSubmit={async (values) => {
                await send(path, "PATCH", { values });
                await cache.invalidateQueries({ queryKey: ["api", path] });
              }}
            />
            <DetailList
              values={fields.map((field) => ({
                label: text(field.label || field.key),
                value:
                  field.kind === "password"
                    ? field.configured
                      ? "已配置"
                      : "未配置"
                    : String(field.value ?? "未设置"),
              }))}
            />
          </CardContent>
        </Card>
      </QueryState>
    </Page>
  );
}

export default PluginsPage;
