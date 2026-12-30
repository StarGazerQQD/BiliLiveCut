import { useState } from "react";
import { useAction, useApi, type Schemas } from "@/api/client";
import { SourceLocationButton } from "@/components/source-location";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { QueryState } from "@/components/workbench";
import { time } from "@/lib/data";

type Chapter = Schemas["Chapter"];
type Draft = { expected: string; entries: (Chapter & { key: number })[] };

export function SessionChapters({ sid }: { sid: number }) {
  const path = `/api/sessions/${sid}/chapters`;
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Draft>();
  const query = useApi<Schemas["ChapterView"]>(path, false, open);
  const save = useAction();
  const view = query.data;
  function change(
    key: number,
    field: "title" | "start" | "end",
    value: string,
  ) {
    setDraft(
      (d) =>
        d && {
          ...d,
          entries: d.entries.map((c) =>
            c.key === key ? { ...c, [field]: value } : c,
          ),
        },
    );
  }
  return (
    <details
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
      className="space-y-3 rounded-2xl border bg-card p-5"
    >
      <summary className="cursor-pointer font-medium">场次章节</summary>
      {open && (
        <QueryState query={query}>
          {view && (
            <>
              <p className="text-sm">
                {view.edition.revision
                  ? `人工版本 ${view.edition.revision} · ${view.edition.actor}`
                  : "按原片和时间线生成的章节"}
              </p>
              {!view.edition.chapters.length && <p>当前没有章节。</p>}
              <ol className="space-y-2">
                {view.edition.chapters.map((c, i) => (
                  <li
                    key={c.start}
                    className="flex flex-wrap items-center gap-2"
                  >
                    <strong>{c.title}</strong>{" "}
                    <span>
                      {time(c.start)} – {time(c.end)}
                    </span>{" "}
                    <SourceLocationButton value={view.locations[i]} />
                  </li>
                ))}
              </ol>
              {!draft ? (
                <Button
                  variant="outline"
                  onClick={() =>
                    setDraft({
                      expected: view.basis,
                      entries: view.edition.chapters.map((c, key) => ({
                        ...c,
                        key,
                      })),
                    })
                  }
                >
                  编辑章节
                </Button>
              ) : (
                <form
                  className="space-y-3"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (draft.entries.length > 4096) return;
                    save.mutate(
                      {
                        path,
                        method: "PUT",
                        body: {
                          expected: draft.expected,
                          chapters: draft.entries.map((c) => ({
                            title: c.title,
                            start: c.start,
                            end: c.end,
                            evidence: c.evidence,
                          })),
                        },
                        success: "章节已保存",
                      },
                      {
                        onSuccess: () => setDraft(undefined),
                        onError: () => {
                          void query.refetch();
                        },
                      },
                    );
                  }}
                >
                  <p className="text-sm">
                    起止时间使用带时区的原片时间。章节按起点排列。
                  </p>
                  {draft.entries.map((c, i) => (
                    <fieldset
                      key={c.key}
                      className="grid gap-2 rounded-lg border p-3 sm:grid-cols-2"
                    >
                      <legend>章节 {i + 1}</legend>
                      <label>
                        标题
                        <Input
                          value={c.title}
                          required
                          maxLength={240}
                          onChange={(e) =>
                            change(c.key, "title", e.target.value)
                          }
                        />
                      </label>
                      <label>
                        起点
                        <Input
                          required
                          value={c.start}
                          onChange={(e) =>
                            change(c.key, "start", e.target.value)
                          }
                        />
                      </label>
                      <label>
                        终点
                        <Input
                          required
                          value={c.end}
                          onChange={(e) => change(c.key, "end", e.target.value)}
                        />
                      </label>
                      <Button
                        type="button"
                        variant="ghost"
                        onClick={() =>
                          setDraft({
                            ...draft,
                            entries: draft.entries.filter(
                              (x) => x.key !== c.key,
                            ),
                          })
                        }
                      >
                        移除章节 {i + 1}
                      </Button>
                    </fieldset>
                  ))}
                  <Button
                    type="button"
                    variant="outline"
                    disabled={draft.entries.length >= 4096}
                    onClick={() =>
                      setDraft({
                        ...draft,
                        entries: [
                          ...draft.entries,
                          {
                            key:
                              Math.max(0, ...draft.entries.map((x) => x.key)) +
                              1,
                            title: "",
                            start: draft.entries.at(-1)?.end || "",
                            end: "",
                            evidence: null,
                          },
                        ],
                      })
                    }
                  >
                    添加章节
                  </Button>
                  {draft.entries.length >= 4096 && (
                    <p role="status">
                      每次最多可保存 4096 个章节。已有 {draft.entries.length}{" "}
                      个，可移除章节后继续编辑。
                    </p>
                  )}
                  {view.basis !== draft.expected && (
                    <p role="alert">
                      章节或原片已变化。请与上方最新章节核对。
                      <Button
                        type="button"
                        variant="outline"
                        onClick={() =>
                          setDraft({ ...draft, expected: view.basis })
                        }
                      >
                        已核对，保留我的草稿
                      </Button>
                    </p>
                  )}
                  {save.error && <p role="alert">{save.error.message}</p>}
                  <Button
                    type="submit"
                    disabled={
                      save.isPending ||
                      view.basis !== draft.expected ||
                      draft.entries.length > 4096
                    }
                  >
                    保存章节
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    onClick={() => setDraft(undefined)}
                  >
                    放弃本次编辑
                  </Button>
                </form>
              )}
            </>
          )}
        </QueryState>
      )}
    </details>
  );
}
