import { useState } from "react";
import { Link } from "react-router";
import { ArrowRight, Search } from "lucide-react";
import { useAuth } from "@/api/auth";
import { PasswordButton } from "@/components/shell";
import { Empty, Page } from "@/components/workbench";
import { Input } from "@/components/ui/input";
import { settingsCatalog } from "@/features/settings-catalog";

export function SettingsPage() {
  const auth = useAuth();
  const [search, setSearch] = useState("");
  const sections = settingsCatalog
    .map((section) => ({
      ...section,
      items: section.items.filter((item) =>
        `${item.label} ${item.description} ${section.title}`
          .toLowerCase()
          .includes(search.trim().toLowerCase()),
      ),
    }))
    .filter((section) => section.items.length);
  return (
    <Page
      eyebrow="PREFERENCES"
      title="设置中心"
      description="按使用场景选择设置，或搜索你想调整的功能。每个分类都直达对应参数。"
      actions={<PasswordButton />}
    >
      <div className="relative max-w-2xl">
        <Search className="absolute top-3 left-3 size-4 text-muted-foreground" />
        <Input
          aria-label="搜索设置功能"
          className="h-11 bg-card pl-10"
          placeholder="想调整什么？例如：性能、线程、邮箱、重连、字幕、模型…"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
      </div>
      <div className="grid items-start gap-8 xl:grid-cols-[190px_1fr]">
        <nav
          aria-label="设置分类"
          className="flex flex-wrap gap-2 xl:sticky xl:top-6 xl:flex-col"
        >
          {sections.map((section) => (
            <a
              href={`#settings-${section.title}`}
              key={section.title}
              className="rounded-lg px-3 py-2 text-sm text-muted-foreground transition hover:bg-muted hover:text-foreground"
            >
              {section.title}
              <span className="ml-2 text-xs">{section.items.length}</span>
            </a>
          ))}
        </nav>
        <div className="space-y-9">
          {sections.map((section, index) => (
            <section
              id={`settings-${section.title}`}
              key={section.title}
              className="scroll-mt-6 space-y-4"
            >
              <div>
                <p className="text-[10px] font-medium tracking-widest text-primary">
                  0{index + 1}
                </p>
                <h2 className="mt-1 text-lg font-semibold">{section.title}</h2>
                <p className="mt-1 text-sm text-muted-foreground">
                  {section.description}
                </p>
              </div>
              <div className="grid gap-3 md:grid-cols-2">
                {section.items.map((item) => (
                  <Link
                    to={item.to}
                    key={item.to}
                    className="group flex items-start justify-between gap-4 rounded-xl border bg-card p-5 transition hover:border-primary/40 hover:bg-primary/3"
                  >
                    <div>
                      <h3 className="font-medium">{item.label}</h3>
                      <p className="mt-2 text-sm leading-6 text-muted-foreground">
                        {item.description}
                      </p>
                    </div>
                    <ArrowRight className="mt-1 size-4 shrink-0 text-muted-foreground transition group-hover:translate-x-1 group-hover:text-primary" />
                  </Link>
                ))}
              </div>
            </section>
          ))}
          {!sections.length && (
            <Empty
              title="没有匹配的设置"
              description="换个关键词，或清空搜索查看全部分类。"
            />
          )}
        </div>
      </div>
      <p className="text-xs text-muted-foreground">
        当前访问方式：
        {auth.mode === "session"
          ? "安全会话"
          : auth.mode === "basic"
            ? "账号认证"
            : "本机访问"}{" "}
        · {auth.username}
      </p>
    </Page>
  );
}

export default SettingsPage;
