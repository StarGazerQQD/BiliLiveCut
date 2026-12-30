import { useRef, useState } from "react";
import { Link } from "react-router";
import { api, useApi, type Schemas } from "@/api/client";
import { useAuth } from "@/api/auth";
import { NarrativePreview } from "@/components/narrative-preview";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { download } from "@/pages/library";
import { useBackgroundJob } from "@/components/background-job";
import { ConfirmButton } from "@/components/workbench";
import { obj } from "@/lib/data";

type View = Schemas["NarrativeView"];
type Range = Schemas["CutRange"];
type Row = { id: string; range: Range; left: string; right: string };
function rowOf(range: Range, id: string): Row {
  return {
    id,
    range,
    left: String(range.start_us / 1e6),
    right: String(range.end_us / 1e6),
  };
}
function bounds(
  left: string,
  right: string,
): Pick<Range, "start_us" | "end_us"> {
  const start_us = Math.round(Number(left) * 1e6),
    end_us = Math.round(Number(right) * 1e6);
  if (
    !left.trim() ||
    !right.trim() ||
    !Number.isSafeInteger(start_us) ||
    !Number.isSafeInteger(end_us) ||
    end_us <= start_us
  )
    throw new Error("请填写入点和晚于入点的出点，单位为场次秒。");
  return { start_us, end_us };
}

function Editor({
  sid,
  candidate,
  visible,
}: {
  sid: number;
  candidate?: number;
  visible: boolean;
}) {
  const nextId = useRef(0);
  const prefix = `/api/sessions/${sid}/narrative`,
    suffix = candidate ? `?candidate=${candidate}` : "";
  const query = useApi<View>(prefix + suffix, false);
  const renderParams = new URLSearchParams(suffix);
  renderParams.set("revision", String(query.data?.draft.revision ?? 0));
  const renderJob = useBackgroundJob(
    prefix + "/render?" + renderParams,
    "编年史渲染",
  );
  const clip = obj(renderJob.result).clip_id;
  const catalog = useApi<Schemas["ArchiveSession"][]>(
    "/api/history/sessions",
    false,
  );
  const [source, setSource] = useState(sid);
  const [creator, setCreator] = useState(false);
  const [page, setPage] = useState(0);
  const host = catalog.data?.find((item) => item.session_id === sid);
  const across = creator && !!host?.creator;
  const scope = across
    ? "platform=" +
      encodeURIComponent(host.platform) +
      "&creator=" +
      encodeURIComponent(host.creator ?? "")
    : "session_id=" + source;
  const [search, setSearch] = useState(""),
    [term, setTerm] = useState("");
  const found = useApi<Schemas["LocatedArchivePage"]>(
    `/api/history/search?${scope}&q=${encodeURIComponent(term)}&offset=${page * 30}`,
    false,
    !!term,
  );
  const chapters = useApi<Schemas["ChapterView"]>(
    `/api/sessions/${source}/chapters`,
    false,
  );
  const [draft, setDraft] = useState<{ revision: number; rows: Row[] }>();
  const [preview, setPreview] = useState<View>(),
    [error, setError] = useState("");
  const [busy, setBusy] = useState(false),
    [conflict, setConflict] = useState(false);
  const [label, setLabel] = useState(""),
    [left, setLeft] = useState(""),
    [right, setRight] = useState("");
  const [owner, setOwner] = useState<number | null>(null);
  const view = draft ? preview : query.data;
  const displayed =
    draft?.rows ||
    query.data?.draft.ranges.map((r, i) => rowOf(r, String(i))) ||
    [];
  function change(rows: Row[]) {
    setDraft({ revision: draft?.revision ?? query.data!.draft.revision, rows });
    setPreview(undefined);
    setError("");
  }
  function pick(
    name: string,
    start: number | null | undefined,
    end: number | null | undefined,
    segment: number | null = null,
  ) {
    setLabel(name);
    setOwner(segment);
    setLeft(start == null ? "" : String(start));
    setRight(end == null || end === start ? "" : String(end));
  }
  function add() {
    try {
      if (!label.trim()) throw new Error("请填写片段名称。");
      change([
        ...displayed,
        rowOf(
          {
            session_id: source,
            label: label.trim(),
            owner,
            ...bounds(left, right),
          },
          `new-${++nextId.current}`,
        ),
      ]);
      pick("", null, null);
    } catch (e) {
      setError((e as Error).message);
    }
  }
  async function submit(mode: "save" | "preview" | "download" | "editors") {
    if (!query.data) return;
    setBusy(true);
    setError("");
    try {
      if (mode === "download" || mode === "editors") {
        const params = new URLSearchParams(suffix);
        if (mode === "editors") params.set("editors", "true");
        params.set("revision", String(query.data.draft.revision));
        await download(
          prefix + "/project?" + params,
          mode === "editors"
            ? "session-" + sid + "-editors.zip"
            : "session-" + sid + "-edit.zip",
        );
      } else {
        const ranges = displayed.map((r) => ({
          ...r.range,
          ...bounds(r.left, r.right),
        }));
        const saved = await api<View>(
          prefix + (mode === "preview" ? "/preview" : "") + suffix,
          {
            method: mode === "preview" ? "POST" : "PUT",
            body: JSON.stringify({
              revision: draft?.revision ?? query.data.draft.revision,
              ranges,
            }),
          },
        );
        setPreview(saved);
        if (mode === "save") {
          await query.refetch();
          setDraft(undefined);
          setConflict(false);
        }
      }
    } catch (e) {
      setError((e as Error).message);
      if ((e as { status?: number }).status === 409) {
        setConflict(true);
        await query.refetch();
      }
    } finally {
      setBusy(false);
    }
  }
  if (!query.data) return <p>{query.error?.message || "读取草稿…"}</p>;
  return (
    <div className="space-y-4 py-3">
      <fieldset disabled={busy} className="space-y-3">
        <label>
          原片场次{" "}
          <select
            value={source}
            onChange={(e) => {
              setSource(Number(e.target.value));
              setPage(0);
              setTerm("");
              pick("", null, null);
            }}
          >
            {(catalog.data || [{ session_id: sid, name: "" }]).map((s) => (
              <option key={s.session_id} value={s.session_id}>
                {s.name || "场次"} #{s.session_id}
              </option>
            ))}
          </select>
        </label>
        <div className="flex flex-wrap items-end gap-2">
          <label>
            从章节选择{" "}
            <select
              value=""
              onChange={(e) => {
                if (!e.target.value) return;
                const i = Number(e.target.value),
                  loc = chapters.data?.locations[i],
                  c = chapters.data?.edition.chapters[i];
                if (c && loc)
                  pick(c.title, loc.session_start_s, loc.session_end_s);
              }}
            >
              <option value="">选择章节</option>
              {chapters.data?.edition.chapters.map((c, i) => (
                <option key={i} value={i}>
                  {c.title}
                </option>
              ))}
            </select>
          </label>
          <label>
            查找互动或字幕
            <Input value={search} onChange={(e) => setSearch(e.target.value)} />
          </label>
          {host?.creator && (
            <label>
              <input
                type="checkbox"
                checked={creator}
                onChange={(e) => {
                  setCreator(e.target.checked);
                  setPage(0);
                }}
              />{" "}
              检索本主播全部场次
            </label>
          )}
          <Button
            variant="outline"
            onClick={() => {
              setPage(0);
              setTerm(search.trim());
            }}
          >
            查找原片
          </Button>
        </div>
        {term && (
          <div>
            {found.error && <p role="alert">{found.error.message}</p>}
            {found.data?.items.map((i) => (
              <Button
                key={i.hit.session_id + ":" + i.hit.record.event.id}
                variant="ghost"
                disabled={
                  i.location?.session_start_s == null ||
                  i.location.status !== "located"
                }
                onClick={() => {
                  if (!i.location) return;
                  setSource(i.location.session_id);
                  pick(
                    i.hit.record.event.text.slice(0, 240) || "互动",
                    i.location?.session_start_s,
                    i.location?.session_end_s,
                    i.location?.spans?.length === 1
                      ? i.location.spans[0].segment_id
                      : null,
                  );
                }}
              >
                {across && "场次 #" + i.location?.session_id + " · "}
                {i.hit.record.event.text || i.hit.record.event.kind}
              </Button>
            ))}
            {found.data?.total === 0 && <p>未找到匹配记录。</p>}
            {found.data && found.data.total > 30 && (
              <div className="flex items-center gap-2">
                <Button
                  variant="outline"
                  disabled={page === 0}
                  onClick={() => setPage(page - 1)}
                >
                  上一页
                </Button>
                第 {page + 1} 页
                <Button
                  variant="outline"
                  disabled={(page + 1) * 30 >= found.data.total}
                  onClick={() => setPage(page + 1)}
                >
                  下一页
                </Button>
              </div>
            )}
          </div>
        )}
        <div className="flex flex-wrap items-end gap-2">
          <label>
            片段名称
            <Input
              maxLength={240}
              value={label}
              onChange={(e) => setLabel(e.target.value)}
            />
          </label>
          <label>
            入点（场次秒）
            <Input
              inputMode="decimal"
              value={left}
              onChange={(e) => setLeft(e.target.value)}
            />
          </label>
          <label>
            出点（场次秒）
            <Input
              inputMode="decimal"
              value={right}
              onChange={(e) => setRight(e.target.value)}
            />
          </label>
          <Button
            variant="outline"
            disabled={displayed.length >= 200}
            onClick={add}
          >
            加入草稿
          </Button>
        </div>
        {displayed.length >= 200 && (
          <p role="status">
            每份草稿最多可提交 200 个选段。已有 {displayed.length}{" "}
            个，可移除选段后继续编辑。
          </p>
        )}
        <ol className="space-y-2">
          {displayed.map((row, i) => (
            <li
              key={row.id}
              className="flex flex-wrap items-center gap-2 rounded-md border p-2"
            >
              <span>
                {i + 1} · 场次 {row.range.session_id}
              </span>
              <Input
                className="w-36"
                aria-label={`片段 ${i + 1} 名称`}
                value={row.range.label}
                onChange={(e) =>
                  change(
                    displayed.map((x, j) =>
                      j === i
                        ? { ...x, range: { ...x.range, label: e.target.value } }
                        : x,
                    ),
                  )
                }
              />
              {(["left", "right"] as const).map((k) => (
                <Input
                  key={k}
                  className="w-24"
                  aria-label={`片段 ${i + 1} ${k === "left" ? "入点" : "出点"}`}
                  inputMode="decimal"
                  value={row[k]}
                  onChange={(e) =>
                    change(
                      displayed.map((x, j) =>
                        j === i ? { ...x, [k]: e.target.value } : x,
                      ),
                    )
                  }
                />
              ))}
              {([-1, 1] as const).map((d) => (
                <Button
                  variant="outline"
                  size="sm"
                  key={d}
                  disabled={i + d < 0 || i + d >= displayed.length}
                  onClick={() => {
                    const arr = displayed.slice();
                    [arr[i], arr[i + d]] = [arr[i + d], arr[i]];
                    change(arr);
                  }}
                >
                  {d < 0 ? "上移" : "下移"}
                </Button>
              ))}
              <Button
                variant="ghost"
                size="sm"
                onClick={() => change(displayed.filter((_, j) => j !== i))}
              >
                移除
              </Button>
            </li>
          ))}
        </ol>
      </fieldset>
      {conflict && draft && (
        <div role="status">
          服务器版本 {query.data.draft.revision} ·{" "}
          <ol>
            {query.data.draft.ranges.map((r, index) => (
              <li key={index}>
                {r.label} · 场次 {r.session_id} · {r.start_us / 1e6}–
                {r.end_us / 1e6} 秒
              </li>
            ))}
          </ol>
          <Button
            variant="outline"
            onClick={() => {
              setDraft(undefined);
              setPreview(undefined);
              setConflict(false);
              setError("");
            }}
          >
            采用服务器版本
          </Button>
          <Button
            variant="outline"
            onClick={() => {
              setDraft({ ...draft, revision: query.data!.draft.revision });
              setConflict(false);
            }}
          >
            核对后保留我的编辑
          </Button>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button
          disabled={busy || !draft || conflict || displayed.length > 200}
          onClick={() => void submit("save")}
        >
          保存多段草稿
        </Button>
        <Button
          variant="outline"
          disabled={busy || !displayed.length || displayed.length > 200}
          onClick={() => void submit("preview")}
        >
          预览顺序
        </Button>
        <Button
          variant="outline"
          disabled={
            busy ||
            !!draft ||
            !displayed.length ||
            !!view?.pieces?.some((p) => !p.media_url)
          }
          onClick={() => void submit("download")}
        >
          下载 Shotcut 工程
        </Button>
        <Button
          variant="outline"
          disabled={
            busy ||
            !!draft ||
            !displayed.length ||
            !!view?.pieces?.some((p) => !p.media_url)
          }
          onClick={() => void submit("editors")}
        >
          导出剪映草稿、FCPXML 与 EDL
        </Button>
        <ConfirmButton
          title="按已保存顺序渲染编年史？"
          description="每段前加入 2 秒标题卡，原片显示日期。将以手选首段登记独立来源，生成的成片需要另外审核和确认投稿。"
          disabled={
            busy ||
            !!draft ||
            renderJob.busy ||
            !query.data.draft.revision ||
            !displayed.length ||
            !!view?.pieces?.some((p) => !p.media_url)
          }
          onConfirm={() => renderJob.submit()}
        >
          渲染编年史
        </ConfirmButton>
      </div>
      {renderJob.feedback}
      {renderJob.progress != null && (
        <span>
          {" "}
          {renderJob.progress}% {renderJob.message}
        </span>
      )}
      {typeof clip === "number" && (
        <div className="space-y-2">
          <video
            className="max-h-80 w-full"
            controls
            preload="none"
            src={"/api/clips/" + clip + "/video"}
          />
          <Link className="underline" to="/clips?status=reviewing">
            前往成片页审核并确认投稿 · 成片 #{clip}
          </Link>
        </div>
      )}
      {error && <p role="alert">{error}</p>}
      {view?.unindexed_sessions?.length ? (
        <p>
          以下场次尚未建立互动索引，导出缺少对应的弹幕标记：
          {view.unindexed_sessions.join("、")}
        </p>
      ) : null}
      {view?.pieces
        ?.filter((p) => !p.media_url)
        .map((p, i) => (
          <p role="alert" key={i}>
            第 {p.item + 1} 段缺少可用原片（{p.status}）。
          </p>
        ))}
      {visible && view && (!draft || preview) && (
        <NarrativePreview
          key={JSON.stringify([view.draft.revision, view.draft.ranges])}
          view={view}
        />
      )}
    </div>
  );
}

export function NarrativeEditor({
  sid,
  candidate,
}: {
  sid: number;
  candidate?: number;
}) {
  const [opened, setOpened] = useState(!!candidate);
  const [visible, setVisible] = useState(!!candidate);
  const auth = useAuth();
  if (auth.role !== "admin") return null;
  return (
    <details
      open={visible}
      onToggle={(e) => {
        setVisible(e.currentTarget.open);
        if (e.currentTarget.open) setOpened(true);
      }}
      className="rounded-md border p-3"
    >
      <summary>多段剪辑草稿{candidate ? ` · 候选 ${candidate}` : ""}</summary>
      {opened && <Editor sid={sid} candidate={candidate} visible={visible} />}
    </details>
  );
}
