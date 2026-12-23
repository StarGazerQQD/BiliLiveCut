import { useSyncExternalStore } from "react";
import { toast } from "sonner";

export interface AuthState {
  ready: boolean;
  authenticated: boolean;
  mode: "local" | "basic" | "session";
  username: string;
  role: "admin" | "reviewer";
  csrf_token: string;
  setup_required: boolean;
  managed_by_environment: boolean;
  error: string;
}

let state: AuthState = {
  ready: false,
  authenticated: false,
  mode: "local",
  username: "",
  role: "admin",
  csrf_token: "",
  setup_required: false,
  managed_by_environment: false,
  error: "",
};
let basic = "";
let booting: Promise<void> | undefined;
let restoreGeneration = 0;
const listeners = new Set<() => void>();
export const getAuth = () => state;
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
export const useAuth = () => useSyncExternalStore(subscribe, getAuth);

function update(next: Partial<AuthState>) {
  restoreGeneration++;
  if (
    (Object.keys(next) as (keyof AuthState)[]).every(
      (key) => state[key] === next[key],
    )
  )
    return;
  state = { ...state, ...next };
  listeners.forEach((listener) => listener());
}

export function authHeaders(write = false): Record<string, string> {
  return {
    ...(basic ? { Authorization: basic } : {}),
    ...(write && state.mode === "session"
      ? { "X-BLC-CSRF": state.csrf_token }
      : {}),
  };
}

async function read(response: Response) {
  const data = await response.json().catch(() => ({}));
  if (!response.ok)
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : `认证失败（${response.status}）`,
    );
  return data;
}

async function restore() {
  const generation = ++restoreGeneration;
  try {
    const reply = await fetch("/auth/status", {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (generation !== restoreGeneration) return;
    if (reply.status === 401 && state.mode === "session") {
      expireAuth();
      return;
    }
    const status = await read(reply);
    if (generation !== restoreGeneration) return;
    if (status?.enabled === true && typeof status.authenticated === "boolean") {
      const changed =
        state.username &&
        status.authenticated &&
        status.username !== state.username;
      update({
        ...status,
        csrf_token: status.authenticated ? (status.csrf_token ?? "") : "",
        mode: "session",
        ready: true,
        error: "",
      });
      if (changed)
        window.dispatchEvent(
          new CustomEvent("blc:identity", { detail: { clear: true } }),
        );
    } else if (status?.enabled === false) {
      const response = await fetch(
        state.role === "reviewer" && basic
          ? "/review/api/queue?limit=1"
          : "/api/dashboard",
        {
          credentials: "same-origin",
          headers: { Accept: "application/json", ...authHeaders() },
        },
      );
      if (generation !== restoreGeneration) return;
      if (response.status === 401)
        update({ ready: true, authenticated: false, mode: "basic", error: "" });
      else {
        await read(response);
        if (generation !== restoreGeneration) return;
        update({
          ready: true,
          authenticated: true,
          mode: basic ? "basic" : "local",
          username: state.username || "本机管理员",
          error: "",
        });
      }
    } else throw new Error("无法识别认证状态，请检查后端连接");
  } catch (error) {
    if (
      generation !== restoreGeneration ||
      (state.mode === "session" && state.authenticated)
    )
      return;
    update({
      ready: true,
      authenticated: false,
      error: error instanceof Error ? error.message : "无法连接后端",
    });
  }
}

export function bootAuth() {
  if (!booting) {
    listenForMediaAuth();
    window.addEventListener("focus", () => {
      if (state.mode === "session") void restore();
    });
    booting = restore();
  }
  return booting;
}

export async function refreshAuth() {
  await restore();
}

export function expireAuth() {
  restoreGeneration++;
  basic = "";
  if (state.authenticated)
    update({
      authenticated: false,
      csrf_token: "",
      error: "登录已失效，草稿已保留。请重新登录后手动重试刚才的操作。",
    });
}

export async function login(username: string, password: string, code?: string) {
  const previous = state.username;
  if (state.mode === "session") {
    if (state.setup_required) {
      await read(
        await fetch("/auth/setup", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
          },
          body: JSON.stringify({ code: code || "", password }),
        }),
      );
    }
    await read(
      await fetch("/auth/login", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({ username, password }),
      }),
    );
    await restore();
    if (!state.authenticated)
      throw new Error(state.error || "登录状态尚未建立，请重试");
  } else {
    const token = `Basic ${btoa(String.fromCharCode(...new TextEncoder().encode(`${username}:${password}`)))}`;
    await read(
      await fetch(
        username === "admin" ? "/api/dashboard" : "/review/api/queue?limit=1",
        {
          credentials: "same-origin",
          headers: { Accept: "application/json", Authorization: token },
        },
      ),
    );
    const mediaAvailable = await prepareMediaAuth();
    basic = token;
    update({
      ready: true,
      authenticated: true,
      mode: "basic",
      username,
      role: username === "admin" ? "admin" : "reviewer",
      error: "",
    });
    if (!mediaAvailable)
      toast.warning(
        "已登录。当前浏览器无法为媒体请求附加认证，视频预览可能不可用。",
      );
  }
  window.dispatchEvent(
    new CustomEvent("blc:identity", {
      detail: { clear: !!previous && previous !== state.username },
    }),
  );
}

async function sessionWrite(path: string, body: Record<string, unknown>) {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...authHeaders(true) },
    body: JSON.stringify(body),
  });
  if (
    response.status === 403 &&
    response.headers.get("X-BLC-CSRF-Required") === "1"
  )
    await restore();
  return read(response);
}

export async function logout(everywhere = false) {
  if (state.mode === "session")
    await sessionWrite("/auth/logout", { everywhere });
  basic = "";
  update({ authenticated: false, csrf_token: "", username: "", error: "" });
  window.dispatchEvent(
    new CustomEvent("blc:identity", { detail: { clear: true } }),
  );
}

export async function changePassword(
  current_password: string,
  password: string,
) {
  await sessionWrite("/auth/password", { current_password, password });
  basic = "";
  update({
    authenticated: false,
    csrf_token: "",
    error: "密码已更新，请重新登录。",
  });
  window.dispatchEvent(
    new CustomEvent("blc:identity", { detail: { clear: true } }),
  );
}

let listeningForMediaAuth = false;

function listenForMediaAuth(): void {
  if (listeningForMediaAuth || !("serviceWorker" in navigator)) return;
  navigator.serviceWorker.addEventListener("message", (event: MessageEvent) => {
    if (
      event.origin !== window.location.origin ||
      !event.source ||
      event.source !== navigator.serviceWorker.controller ||
      event.data?.type !== "blc:media-auth-request" ||
      event.ports.length !== 1
    )
      return;
    const port = event.ports[0];
    port.postMessage({
      authorization: state.authenticated && state.mode === "basic" ? basic : "",
    });
    port.close();
  });
  listeningForMediaAuth = true;
}

export async function prepareMediaAuth() {
  if (!("serviceWorker" in navigator) || !window.isSecureContext) return false;
  const abort = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    listenForMediaAuth();
    const worker = navigator.serviceWorker;
    const controlled = new Promise<boolean>((resolve) => {
      worker.addEventListener(
        "controllerchange",
        () => resolve(!!worker.controller),
        { signal: abort.signal },
      );
    });
    return await Promise.race([
      worker
        .register("/media-auth.js")
        .then(() => (worker.controller ? true : controlled)),
      new Promise<boolean>((resolve) => {
        timer = setTimeout(() => resolve(false), 5000);
      }),
    ]);
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
    abort.abort();
  }
}
