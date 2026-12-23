import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import { toast } from "sonner";
import { obj } from "@/lib/data";
import { authHeaders, expireAuth, refreshAuth, useAuth } from "./auth";
import {
  endpoint,
  type EndpointInput,
  type GetResponse,
  type HttpMethod,
  type PathsForMethod,
  type ResponseOf,
  type TypedGetUrl,
} from "./command";
import { eventsConnected } from "./events";
import type { paths, components } from "./schema";

export type Schemas = components["schemas"];
export type ApiPath = keyof paths;
export type Row = Record<string, unknown>;

export class ApiError extends Error {
  status: number;
  retryAfter: number;
  constructor(message: string, status: number, retryAfter = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

export function allowsAutomaticRefresh(error: unknown): boolean {
  return !(
    error instanceof ApiError &&
    error.status >= 400 &&
    error.status < 500
  );
}

let pauseUntil = 0;
export const getPauseUntil = () => pauseUntil;

export function pauseRequests(value: string | null, fallbackSeconds = 60) {
  const now = Date.now();
  const seconds =
    value && /^\d+$/.test(value)
      ? Number(value)
      : value
        ? (Date.parse(value) - now) / 1000
        : fallbackSeconds;
  const delay = Number.isFinite(seconds * 1000)
    ? Math.max(1, seconds)
    : fallbackSeconds;
  pauseUntil = Math.max(pauseUntil, now + delay * 1000);
  window.dispatchEvent(
    new CustomEvent("blc:rate-limit", { detail: pauseUntil }),
  );
  return (pauseUntil - now) / 1000;
}

function message(data: unknown, status: number) {
  if (data && typeof data === "object" && "detail" in data) {
    const detail = (data as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail))
      return detail
        .map((item) => {
          const field = Array.isArray(item.loc)
            ? item.loc.slice(1).join(".")
            : "";
          return `${field ? `${field}：` : ""}${item.msg || "字段格式不正确"}`;
        })
        .join("；");
  }
  if (status === 413) return "文件或请求内容超过服务允许的大小（413）";
  return status === 429 ? "请求频率过高，请稍后重试" : `请求失败（${status}）`;
}

export async function api<P extends TypedGetUrl>(
  path: P,
  options?: Omit<RequestInit, "method"> & { method?: "GET" },
): Promise<GetResponse<P>>;
export async function api<T = unknown>(
  path: string,
  options?: RequestInit,
): Promise<T>;
export async function api<T = unknown>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  if (Date.now() < pauseUntil)
    throw new ApiError(
      "请求已暂停，请等待限流窗口恢复",
      429,
      Math.ceil((pauseUntil - Date.now()) / 1000),
    );
  const method = options.method || "GET";
  const write = !["GET", "HEAD", "OPTIONS"].includes(method);
  const response = await fetch(path, {
    ...options,
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      ...(options.body && typeof options.body === "string"
        ? { "Content-Type": "application/json" }
        : {}),
      ...authHeaders(write),
      ...options.headers,
    },
  });
  const contentType = response.headers.get("content-type") || "";
  let data: unknown;
  if (response.status !== 204 && contentType.includes("json")) {
    try {
      data = await response.json();
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      if (response.ok) throw new ApiError("服务返回了无效的 JSON 响应", 502);
    }
  }
  if (!response.ok)
    throw await httpError(response.status, data, (key) =>
      response.headers.get(key),
    );
  if (response.status !== 204 && !contentType.includes("json"))
    throw new ApiError("服务返回了非 JSON 响应，请检查前后端代理配置", 502);
  return data as T;
}

async function httpError(
  status: number,
  data: unknown,
  header: (key: string) => string | null,
) {
  if (
    status === 401 ||
    (status === 403 &&
      (data as { detail?: string } | undefined)?.detail === "认证失败")
  )
    expireAuth();
  if (status === 403 && header("X-BLC-CSRF-Required") === "1")
    await refreshAuth();
  const retryAfter = status === 429 ? pauseRequests(header("Retry-After")) : 0;
  return new ApiError(message(data, status), status, retryAfter);
}

export const send = <T = unknown>(
  path: string,
  method: string,
  body?: unknown,
) =>
  api<T>(path, {
    method,
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });

export function typedRequest<
  P extends keyof paths,
  M extends HttpMethod & keyof paths[P],
>(
  template: P,
  method: M,
  params?: EndpointInput<paths[P][M]> & {
    path?: Record<string, string | number>;
    query?: Record<string, boolean | string | number | undefined | null>;
    body?: unknown;
  },
  options: Omit<RequestInit, "method" | "body"> = {},
): Promise<ResponseOf<P, M>> {
  const built = (
    endpoint as unknown as (
      t: P,
      m: M,
      p?: unknown,
    ) => { path: string; method: string; body?: unknown }
  )(template, method, params);
  return api<ResponseOf<P, M>>(built.path, {
    ...options,
    method: built.method,
    ...(built.body !== undefined ? { body: JSON.stringify(built.body) } : {}),
  });
}

export function useApi<P extends TypedGetUrl>(
  path: P,
  interval?: number | false,
  enabled?: boolean,
): UseQueryResult<GetResponse<P>, Error>;
export function useApi<T = unknown>(
  path: string,
  interval?: number | false,
  enabled?: boolean,
): UseQueryResult<T, Error>;
export function useApi<T = unknown>(
  path: string,
  interval: number | false = 5000,
  enabled = true,
) {
  const auth = useAuth();
  return useQuery<T>({
    queryKey: ["api", path],
    queryFn: ({ signal }) => api<T>(path, { signal }),
    enabled: auth.ready && auth.authenticated && enabled,
    staleTime: 3000,
    refetchInterval: (query) => {
      const error = query.state.error;
      if (!allowsAutomaticRefresh(error)) return false;
      return typeof interval === "number"
        ? Math.min(
            60000,
            Math.max(interval, eventsConnected() ? 30000 : 0) *
              2 ** Math.min(query.state.fetchFailureCount, 4),
          )
        : false;
    },
    refetchIntervalInBackground: false,
    retry: (count, error) =>
      count < 2 && (!(error instanceof ApiError) || error.status >= 500),
  });
}

export function useTypedApi<P extends PathsForMethod<"get">>(
  template: P,
  params?: EndpointInput<paths[P]["get"]> & {
    path?: Record<string, string | number>;
    query?: Record<string, boolean | string | number | undefined | null>;
  },
  interval: number | false = 5000,
  enabled = true,
): UseQueryResult<ResponseOf<P, "get">, Error> {
  const built = (
    endpoint as unknown as (t: P, m: "get", p?: unknown) => { path: string }
  )(template, "get", params);
  return useApi<ResponseOf<P, "get">>(built.path, interval, enabled);
}

export function acceptedJobId(value: unknown): string | undefined {
  const data = obj(value);
  const job = obj(data.job);
  const id = job.id ?? data.job_id;
  return typeof id === "string" &&
    (data.status === "accepted" ||
      data.status === "queued" ||
      job.status === "queued")
    ? id
    : undefined;
}

export function useAction() {
  const query = useQueryClient();
  return useMutation({
    mutationFn: ({
      path,
      method = "POST",
      body,
    }: {
      path: string;
      method?: string;
      body?: unknown;
      success?: string;
    }) => send(path, method, body),
    retry: false,
    onSuccess: (result, variables) => {
      const data = obj(result);
      if (data.status === "accepted" || acceptedJobId(result))
        toast.info("后台作业已受理");
      else if (typeof data.requested === "boolean" && "session_id" in data)
        toast.info(
          data.requested ? "场次处理请求已登记" : "本次未新增场次处理请求",
        );
      else toast.success(variables.success || "操作已完成");
      void query.invalidateQueries({ queryKey: ["api"] });
    },
    onError: (error) => toast.error(error.message),
  });
}

export function upload(
  path: string,
  file: File,
  progress: (value: number) => void,
  signal: AbortSignal,
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    if (Date.now() < pauseUntil) {
      reject(new ApiError("请求已暂停，请稍后手动继续上传", 429));
      return;
    }
    const request = new XMLHttpRequest();
    request.open("PUT", path);
    request.withCredentials = true;
    request.setRequestHeader("Content-Type", "application/octet-stream");
    Object.entries(authHeaders(true)).forEach(([key, value]) =>
      request.setRequestHeader(key, value),
    );
    request.upload.onprogress = (event) => {
      if (event.lengthComputable)
        progress(Math.round((event.loaded / event.total) * 100));
    };
    const abort = () => request.abort();
    signal.addEventListener("abort", abort, { once: true });
    request.onloadend = () => signal.removeEventListener("abort", abort);
    request.onerror = () =>
      reject(new Error("上传连接中断，已上传的文件保留，可从导入记录继续"));
    request.onabort = () =>
      reject(new DOMException("上传已停止", "AbortError"));
    request.onload = () => {
      const ok = request.status >= 200 && request.status < 300;
      let data: unknown;
      try {
        if (request.status !== 204) data = JSON.parse(request.responseText);
      } catch {
        if (ok) {
          reject(new ApiError("上传响应无效，请检查导入记录后重试", 502));
          return;
        }
      }
      if (ok) resolve(data);
      else
        void httpError(request.status, data, (key) =>
          request.getResponseHeader(key),
        ).then(reject, reject);
    };
    if (signal.aborted) reject(new DOMException("上传已停止", "AbortError"));
    else request.send(file);
  });
}
