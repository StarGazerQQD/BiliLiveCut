import type { paths } from "./schema";

export type HttpMethod = "get" | "post" | "put" | "patch" | "delete";

export type PathsForMethod<M extends HttpMethod> = {
  [P in keyof paths]: paths[P][M] extends Record<string, unknown> ? P : never;
}[keyof paths];

type JsonBody<Content> = Content extends { "application/json": infer Body }
  ? Body
  : never;

type ExtractSuccessContent<Responses> = Responses extends {
  200: { content: infer C };
}
  ? JsonBody<C>
  : Responses extends { 201: { content: infer C } }
    ? JsonBody<C>
    : Responses extends { 202: { content: infer C } }
      ? JsonBody<C>
      : unknown;

export type OperationResponse<Op> = Op extends { responses: infer R }
  ? ExtractSuccessContent<R>
  : unknown;

export type ResponseOf<
  P extends keyof paths,
  M extends HttpMethod,
> = OperationResponse<paths[P][M]>;

export type StaticGetPath = {
  [P in PathsForMethod<"get">]: P extends `${string}{${string}}${string}`
    ? never
    : P;
}[PathsForMethod<"get">];

export type TypedGetUrl = StaticGetPath | `${StaticGetPath}?${string}`;

export type GetResponse<U extends string> = U extends `${infer Base}?${string}`
  ? Base extends PathsForMethod<"get">
    ? ResponseOf<Base, "get">
    : unknown
  : U extends PathsForMethod<"get">
    ? ResponseOf<U, "get">
    : unknown;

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
      : { body?: never };

type Input<Operation> = Operation extends { parameters: infer Params }
  ? Params & Payload<Operation>
  : never;

type CommandParams = {
  path: Record<string, string | number>;
  query?: Record<string, boolean | string | number>;
  body?: unknown;
};

type EndpointParams = {
  path?: Record<string, string | number>;
  query?: Record<string, boolean | string | number | undefined | null>;
  body?: unknown;
};

type CleanParams<Params> = Params extends {
  query?: infer Q;
  path?: infer P;
}
  ? ([P] extends [never]
      ? { path?: never }
      : undefined extends P
        ? { path?: P }
        : { path: P }) &
      ([Q] extends [never]
        ? { query?: never }
        : undefined extends Q
          ? { query?: Q }
          : { query: Q })
  : Record<string, never>;

export type EndpointInput<Op> = Op extends { parameters: infer Params }
  ? CleanParams<Params> & Payload<Op>
  : Record<string, never>;

type RequiredKeys<T> = {
  [K in keyof T]-?: Record<string, never> extends Pick<T, K> ? never : K;
}[keyof T];

function formatUrl(
  template: string,
  path?: Record<string, string | number>,
  query?: Record<string, boolean | string | number | undefined | null>,
): string {
  const url = template.replace(/\{([^}]+)\}/g, (_part, key: string) => {
    const value = path?.[key];
    if (
      value === undefined ||
      (typeof value === "number"
        ? !Number.isSafeInteger(value) || value <= 0
        : !value || value === "." || value === "..")
    ) {
      throw new Error("操作对象编号无效");
    }
    return encodeURIComponent(value);
  });
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null) {
      search.set(key, String(value));
    }
  }
  return search.size ? `${url}?${search.toString()}` : url;
}

// 只接受带路径参数的 JSON 操作，上传、流式读取仍由原有客户端处理。
export function command<P extends keyof paths, M extends "post" | "patch">(
  template: P,
  method: M,
  params: Input<paths[P][M]> & CommandParams,
): { path: string; method: string; body?: unknown } {
  const { path, query, body }: CommandParams = params;
  return {
    path: formatUrl(String(template), path, query),
    method: method.toUpperCase(),
    ...(body !== undefined ? { body } : {}),
  };
}

/**
 * 基于 schema.d.ts 的全站通用强类型端点构造器，支持 GET/POST/PUT/PATCH/DELETE 及无参/有参路由。
 */
export function endpoint<
  P extends keyof paths,
  M extends HttpMethod & keyof paths[P],
>(
  template: P,
  method: M,
  ...args: RequiredKeys<EndpointInput<paths[P][M]>> extends never
    ? [params?: EndpointInput<paths[P][M]> & EndpointParams]
    : [params: EndpointInput<paths[P][M]> & EndpointParams]
): {
  path: string;
  method: Uppercase<M>;
  body?: EndpointInput<paths[P][M]> extends { body?: infer B } ? B : undefined;
} {
  const params = (args[0] ?? {}) as EndpointParams;
  return {
    path: formatUrl(String(template), params.path, params.query),
    method: method.toUpperCase() as Uppercase<M>,
    ...(params.body !== undefined ? { body: params.body as never } : {}),
  };
}
