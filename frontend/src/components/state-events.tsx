import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { authHeaders, expireAuth, useAuth } from "@/api/auth";
import {
  allowsAutomaticRefresh,
  getPauseUntil,
  pauseRequests,
} from "@/api/client";
import { watchEvents, type EventTopic } from "@/api/events";

function affected(path: unknown, topics: Set<EventTopic>) {
  if (typeof path !== "string") return false;
  const url = path.split("?")[0];
  if (/^\/api\/(jobs|recording-imports)(\/|$)/.test(url) && topics.has("jobs"))
    return true;
  if (
    topics.has("review") &&
    /^(\/(review|collection)\/api|\/api\/(candidates|clips|events|topics|sessions|dashboard|analytics|uploads|history|progress|tasks))(\/|$)/.test(
      url,
    )
  )
    return true;
  return (
    topics.has("state") && /^\/(api|(review|collection)\/api)(\/|$)/.test(url)
  );
}

export function StateEvents() {
  const auth = useAuth();
  const query = useQueryClient();
  useEffect(() => {
    if (!auth.ready || !auth.authenticated) return;
    const controller = new AbortController();
    let pending: ReturnType<typeof setTimeout> | undefined;
    const topics = new Set<EventTopic>();
    let all = false;
    const refresh = (changes?: EventTopic[]) => {
      if (controller.signal.aborted || document.visibilityState === "hidden")
        return;
      if (changes) changes.forEach((topic) => topics.add(topic));
      else all = true;
      if (pending) return;
      pending = setTimeout(() => {
        pending = undefined;
        const full = all;
        const batch = new Set(topics);
        all = false;
        topics.clear();
        if (
          !controller.signal.aborted &&
          document.visibilityState !== "hidden" &&
          Date.now() >= getPauseUntil()
        )
          void query.invalidateQueries({
            queryKey: ["api"],
            predicate: (item) =>
              (full || affected(item.queryKey[1], batch)) &&
              allowsAutomaticRefresh(item.state.error),
          });
      }, 200);
    };
    const stop = () => controller.abort();
    const onVisibility = () => refresh();
    window.addEventListener("blc:identity", stop);
    document.addEventListener("visibilitychange", onVisibility);
    void watchEvents({
      signal: controller.signal,
      headers: authHeaders,
      pausedUntil: getPauseUntil,
      rateLimited: (value) => pauseRequests(value, 30),
      refresh,
      expired: expireAuth,
    });
    return () => {
      stop();
      clearTimeout(pending);
      window.removeEventListener("blc:identity", stop);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [
    auth.ready,
    auth.authenticated,
    auth.mode,
    auth.username,
    auth.role,
    auth.csrf_token,
    query,
  ]);
  return null;
}
