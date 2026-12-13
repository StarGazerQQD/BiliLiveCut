import type { paths } from "./schema";

type Payload<Operation> = Operation extends { requestBody?: never }
  ? { body?: never }
  : Operation extends {
        requestBody: { content: { "application/json": infer Body } };
      }
    ? { body: Body }
    : Operation extends {
          requestBody?: { content: { "application/json": infer Body } };
        }
      ? { body?: Body }
      : never;

type Input<Operation> = Operation extends { parameters: infer Params }
  ? Params & Payload<Operation>
  : never;

type CommandParams = {
  path: Record<string, string | number>;
  query?: Record<string, boolean | string | number>;
  body?: unknown;
};

// 只接受带路径参数的 JSON 操作，上传、流式读取仍由原有客户端处理。
export function command<P extends keyof paths, M extends "post" | "patch">(
  template: P,
  method: M,
  params: Input<paths[P][M]> & CommandParams,
): { path: string; method: string; body?: unknown } {
  const { path, query, body }: CommandParams = params;
  const url = template.replace(/\{([^}]+)\}/g, (_part, key: string) => {
    const value = path[key];
    if (
      typeof value === "number"
        ? !Number.isSafeInteger(value) || value <= 0
        : !value || value === "." || value === ".."
    ) {
      throw new Error("操作对象编号无效");
    }
    return encodeURIComponent(value);
  });
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {}))
    search.set(key, String(value));
  return {
    path: search.size ? url + "?" + search.toString() : url,
    method: method.toUpperCase(),
    ...(body !== undefined ? { body } : {}),
  };
}
