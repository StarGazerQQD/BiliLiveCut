import { useState, type FormEvent } from "react";
import { useAction } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  card,
  categories,
  forms,
  options,
  scoped,
  scopeNames,
  type LocalSource,
  type Scope,
  type Version,
} from "./shared";

export function CreateEntry({
  onCreated,
}: {
  onCreated: (entry: string) => void;
}) {
  const action = useAction();
  const [scope, setScope] = useState<Scope>("global");
  const [category, setCategory] = useState("knowledge");
  const [sources, setSources] = useState<LocalSource[]>([]);
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const instant = (name: string) =>
      data.get(name) ? new Date(String(data.get(name))).toISOString() : null;
    action.mutate(
      {
        path: "/api/knowledge",
        body: {
          scope,
          session_id: scoped(scope) ? Number(data.get("session")) : null,
          statement: {
            topic: data.get("topic"),
            body: data.get("body"),
            category: data.get("category"),
            form: data.get("form"),
            vocabulary: data.get("term")
              ? {
                  term: data.get("term"),
                  variant: data.get("variant") || null,
                }
              : null,
            effective_from: instant("from"),
            effective_until: instant("until"),
          },
          sources,
        },
      },
      {
        onSuccess: (result) => {
          form.reset();
          setScope("global");
          setCategory("knowledge");
          setSources([]);
          onCreated((result as Version).entry);
        },
      },
    );
  }
  return (
    <details className={card}>
      <summary className="cursor-pointer font-medium">添加记录</summary>
      <form className="grid gap-3" onSubmit={submit}>
        <div className="flex flex-wrap gap-3">
          <label>
            范围{" "}
            <select
              className="native-select"
              value={scope}
              onChange={(e) => setScope(e.target.value as Scope)}
            >
              {options(scopeNames)}
            </select>
          </label>
          {scoped(scope) && (
            <label>
              归属场次编号{" "}
              <Input name="session" type="number" min="1" required />
            </label>
          )}
          <label>
            类型{" "}
            <select
              name="category"
              className="native-select"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              {options(categories)}
            </select>
          </label>
          <label>
            记录形式{" "}
            <select name="form" className="native-select">
              {options(forms)}
            </select>
          </label>
        </div>
        <label>
          主题
          <Input name="topic" required maxLength={200} />
        </label>
        <label>
          内容
          <textarea
            className="w-full rounded-md border bg-background p-2"
            name="body"
            required
            maxLength={8000}
          />
        </label>
        {category === "knowledge" &&
          (scope === "creator" || scope === "session") && (
            <details>
              <summary>用于后续转写的词条</summary>
              <label>
                标准词
                <Input name="term" maxLength={200} />
              </label>
              <label>
                识别后需要替换的误写（可选）
                <Input name="variant" maxLength={200} />
              </label>
              <p>确认后，标准词会随本范围内后续转写的提示发送给所选引擎。</p>
            </details>
          )}
        <details>
          <summary>有效时间</summary>
          <div className="flex flex-wrap gap-3">
            <label>
              开始
              <Input name="from" type="datetime-local" />
            </label>
            <label>
              截止
              <Input name="until" type="datetime-local" />
            </label>
          </div>
        </details>
        {sources.map((source, i) => (
          <div key={i} className="flex flex-wrap items-end gap-2">
            <label>
              素材类型{" "}
              <select
                className="native-select"
                value={source.kind}
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i
                        ? { ...s, kind: e.target.value as LocalSource["kind"] }
                        : s,
                    ),
                  )
                }
              >
                <option value="audio">原片录音</option>
                <option value="chat">弹幕</option>
              </select>
            </label>
            <label>
              素材场次
              <Input
                type="number"
                value={source.session_id || ""}
                min="1"
                required
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i
                        ? { ...s, session_id: Number(e.target.value) }
                        : s,
                    ),
                  )
                }
              />
            </label>
            <label>
              {source.kind === "audio" ? "分段编号" : "弹幕编号"}
              <Input
                type="number"
                value={source.row_id || ""}
                min="1"
                required
                onChange={(e) =>
                  setSources(
                    sources.map((s, j) =>
                      j === i ? { ...s, row_id: Number(e.target.value) } : s,
                    ),
                  )
                }
              />
            </label>
            <Button
              type="button"
              variant="ghost"
              onClick={() => setSources(sources.filter((_, j) => j !== i))}
            >
              移除来源
            </Button>
          </div>
        ))}
        <div className="flex gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={sources.length >= 32}
            onClick={() =>
              setSources([
                ...sources,
                { kind: "audio", session_id: 0, row_id: 0 },
              ])
            }
          >
            关联素材
          </Button>
          <Button type="submit" disabled={action.isPending}>
            保存记录
          </Button>
        </div>
      </form>
    </details>
  );
}
