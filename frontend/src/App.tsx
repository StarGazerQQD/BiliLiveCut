import { lazy, Suspense, type ReactNode } from "react";
import {
  createBrowserRouter,
  Navigate,
  Outlet,
  RouterProvider,
  useRouteError,
} from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Toaster } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SessionBoundary } from "@/components/session";
import { StateEvents } from "@/components/state-events";
import { OnboardingProvider } from "@/components/onboarding";
import { Shell } from "@/components/shell";
import { useAuth } from "@/api/auth";
import { Empty } from "@/components/workbench";
import { Skeleton } from "@/components/ui/skeleton";
const Overview = lazy(() => import("./pages/overview")),
  Rooms = lazy(() => import("./pages/rooms")),
  Imports = lazy(() => import("./pages/imports")),
  Notifications = lazy(() => import("./pages/notifications")),
  Configuration = lazy(() => import("./pages/configuration"));
const Recording = lazy(() => import("./pages/library/recording-page")),
  Schedules = lazy(() => import("./pages/library/schedules-page")),
  Transcripts = lazy(() => import("./pages/library/transcripts-page")),
  Danmaku = lazy(() => import("./pages/library/danmaku-page")),
  Clips = lazy(() => import("./pages/library/clips-page"));
const Settings = lazy(() => import("./pages/admin/settings-page")),
  Performance = lazy(() => import("./pages/admin/performance-page")),
  Automation = lazy(() => import("./pages/admin/automation-page")),
  Llm = lazy(() => import("./pages/admin/llm-page")),
  BiliLogin = lazy(() => import("./pages/admin/bilibili-login-page")),
  Plugins = lazy(() => import("./pages/admin/plugins-page")),
  PluginSettings = lazy(() =>
    import("./pages/admin/plugins-page").then((m) => ({
      default: m.PluginSettingsPage,
    })),
  ),
  Templates = lazy(() => import("./pages/admin/templates-page"));
const ops = (
  key:
    | "TasksPage"
    | "UploadsPage"
    | "LogsPage"
    | "TrendsPage"
    | "AnalyticsPage"
    | "MonitorPage",
) =>
  lazy(() => import("./pages/operations").then((m) => ({ default: m[key] })));
const Tasks = ops("TasksPage"),
  Uploads = ops("UploadsPage"),
  Logs = ops("LogsPage"),
  Trends = ops("TrendsPage"),
  Analytics = ops("AnalyticsPage"),
  Monitor = ops("MonitorPage");
const Sessions = lazy(() =>
  import("./pages/sessions").then((m) => ({ default: m.SessionsPage })),
);
const Knowledge = lazy(() => import("./pages/knowledge/knowledge-page"));
const ReviewQueue = lazy(() => import("./pages/review/review-queue-page"));
const Review = lazy(() => import("./pages/review/review-editor-page"));
const Topics = lazy(() =>
  import("./pages/topics").then((m) => ({ default: m.TopicsPage })),
);
const Collection = lazy(() =>
  import("./pages/topics").then((m) => ({ default: m.CollectionPage })),
);
function AdminOnly() {
  return useAuth().role === "reviewer" ? (
    <Navigate to="/review" replace />
  ) : (
    <Outlet />
  );
}
function Load({ children }: { children: ReactNode }) {
  return (
    <Suspense
      fallback={
        <div className="space-y-5" role="status" aria-label="正在加载页面">
          <Skeleton className="h-10 w-64" />
          <Skeleton className="h-64 w-full" />
        </div>
      }
    >
      {children}
    </Suspense>
  );
}
function RouteError() {
  const error = useRouteError();
  return (
    <div className="m-8">
      <Empty
        title="页面暂时无法显示"
        description={
          error instanceof Error ? error.message : "请重新加载页面后重试。"
        }
        action={
          <button className="native-select" onClick={() => location.reload()}>
            重新加载
          </button>
        }
      />
    </div>
  );
}
const pages: [string, ReactNode][] = [
  ["/rooms", <Rooms key="/rooms" />],
  ["/recording", <Recording key="/recording" />],
  ["/imports", <Imports key="/imports" />],
  ["/schedules", <Schedules key="/schedules" />],
  ["/transcripts", <Transcripts key="/transcripts" />],
  ["/danmaku", <Danmaku key="/danmaku" />],
  ["/knowledge", <Knowledge key="/knowledge" />],
  ["/sessions", <Sessions key="/sessions" />],
  ["/topics", <Topics key="/topics" />],
  ["/collection/:id", <Collection key="/collection/:id" />],
  ["/clips", <Clips key="/clips" />],
  ["/uploads", <Uploads key="/uploads" />],
  ["/trends", <Trends key="/trends" />],
  ["/tasks", <Tasks key="/tasks" />],
  ["/analytics", <Analytics key="/analytics" />],
  ["/monitor", <Monitor key="/monitor" />],
  ["/logs", <Logs key="/logs" />],
  ["/settings", <Settings key="/settings" />],
  ["/settings/performance", <Performance key="/settings/performance" />],
  ["/settings/notifications", <Notifications key="/settings/notifications" />],
  ["/settings/configuration", <Configuration key="/settings/configuration" />],
  ["/settings/automation", <Automation key="/settings/automation" />],
  ["/settings/llm", <Llm key="/settings/llm" />],
  ["/settings/login", <BiliLogin key="/settings/login" />],
  ["/settings/plugins", <Plugins key="/settings/plugins" />],
  ["/plugins/:id/settings", <PluginSettings key="/plugins/:id/settings" />],
  ["/settings/subtitles", <Templates key="/settings/subtitles" />],
  ["/settings/intros", <Templates key="/settings/intros" intro />],
];
export const router = createBrowserRouter([
  {
    element: (
      <SessionBoundary>
        <OnboardingProvider>
          <Shell />
        </OnboardingProvider>
      </SessionBoundary>
    ),
    errorElement: <RouteError />,
    children: [
      {
        element: <AdminOnly />,
        children: [
          {
            index: true,
            element: (
              <Load>
                <Overview />
              </Load>
            ),
          },
          ...pages.map(([path, element]) => ({
            path,
            element: <Load>{element}</Load>,
          })),
        ],
      },
      {
        path: "/review",
        element: (
          <Load>
            <ReviewQueue />
          </Load>
        ),
      },
      { path: "/review/queue", element: <Navigate to="/review" replace /> },
      {
        path: "/review/:id",
        element: (
          <Load>
            <Review />
          </Load>
        ),
      },
      {
        path: "*",
        element: (
          <Empty
            title="没有找到这个页面"
            description="使用侧栏导航或快捷搜索前往需要的功能。"
          />
        ),
      },
    ],
  },
]);
const query = new QueryClient({
  defaultOptions: {
    queries: { refetchOnWindowFocus: false },
    mutations: { retry: false },
  },
});
export default function App() {
  return (
    <QueryClientProvider client={query}>
      <StateEvents />
      <TooltipProvider>
        <RouterProvider router={router} />
        <Toaster richColors closeButton position="bottom-right" />
      </TooltipProvider>
    </QueryClientProvider>
  );
}
