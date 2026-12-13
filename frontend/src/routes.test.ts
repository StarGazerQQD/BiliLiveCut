import { readFileSync } from "node:fs";
import { resolvePath, type RouteObject } from "react-router";
import { expect, it } from "vitest";
import { router } from "./App";

function pagePaths(routes: RouteObject[], parent = "/"): string[] {
  return routes.flatMap(({ path, index, children }) => {
    if (path === "*") return [];
    const current = path ? resolvePath(path, parent).pathname : parent;
    return [
      ...(index || (path && !children) ? [current] : []),
      ...pagePaths(children ?? [], current),
    ];
  });
}

it("Nginx 允许所有已注册页面直达并拒绝未知页面", () => {
  const config = readFileSync("nginx.conf", "utf8");
  const rule = config.match(/if \(\$uri !~ "([^"]+)"/);
  if (!rule) throw new Error("找不到 Nginx 页面规则");
  const allowed = new RegExp(rule[1]);
  const pages = pagePaths(router.routes);
  expect(pages).toEqual(
    expect.arrayContaining([
      "/",
      "/collection/:id",
      "/review/:id",
      "/plugins/:id/settings",
    ]),
  );
  for (const page of pages) {
    const url = page.replace(
      ":id",
      page.startsWith("/plugins/") ? "example-plugin" : "17",
    );
    expect(url).toMatch(allowed);
    if (url !== "/") expect(url + "/").toMatch(allowed);
  }
  for (const url of [
    "/unknown",
    "/review/invalid",
    "/api/rooms",
    "/settings/unknown",
  ]) {
    expect(url).not.toMatch(allowed);
  }
});
