import { useState } from "react";
import { api, send, type Schemas } from "@/api/client";
import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/workbench";

type Clip = Schemas["ClipItem"];
function nextSlot(index: number) {
  const d = new Date();
  d.setDate(d.getDate() + 1 + Math.floor(index / 3));
  d.setHours([12, 18, 21][index % 3], 0, 0, 0);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16);
}

export function PublishSchedule({ refresh }: { refresh: () => void }) {
  const [clips, setClips] = useState<Clip[]>([]);
  const [platforms, setPlatforms] = useState<string[]>([]);
  const [targets, setTargets] = useState<string[]>([]);
  const [slots, setSlots] = useState<{ id: number; at: string }[]>([]);
  const [message, setMessage] = useState("");
  const [session, setSession] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadedAt, setLoadedAt] = useState(0);
  async function load() {
    setBusy(true);
    setMessage("");
    setTargets([]);
    setSlots([]);
    setPlatforms([]);
    setClips([]);
    try {
      const names = await api<string[]>("/api/uploads/schedule");
      const options = await api<Clip[]>(
        "/api/clips?limit=200" +
          (session ? "&session_id=" + encodeURIComponent(session) : ""),
      );
      setPlatforms(names);
      setLoadedAt(Date.now());
      setClips(options.filter((c) => c.status !== "rejected"));
      if (!names.length) setMessage("请先启用 biliup 或投稿插件");
      else if (!options.length) setMessage("未找到成片");
    } catch (e) {
      setMessage(e instanceof Error ? e.message : "加载失败");
    } finally {
      setBusy(false);
    }
  }
  const valid = slots.every(
    ({ at }, i) =>
      new Date(at).getTime() > loadedAt &&
      (!i ||
        new Date(at).getTime() - new Date(slots[i - 1].at).getTime() >= 60000),
  );
  return (
    <details className="rounded-lg border p-4">
      <summary className="cursor-pointer font-medium">错峰投稿</summary>
      <p>
        按选择顺序从明天开始排班，时间采用浏览器本地时区。请先核对自动上传和直播间授权。
      </p>
      <label>
        场次编号{" "}
        <input
          type="number"
          min="1"
          placeholder="最近 200 条"
          value={session}
          onChange={(e) => setSession(e.target.value)}
          disabled={busy}
        />
      </label>
      <Button onClick={() => void load()} disabled={busy}>
        加载成片和平台
      </Button>
      <p role="status">{message}</p>
      <div className="my-3 flex flex-wrap gap-4">
        {platforms.map((name) => (
          <label key={name}>
            <input
              type="checkbox"
              checked={targets.includes(name)}
              onChange={(e) =>
                setTargets(
                  e.target.checked
                    ? [...targets, name]
                    : targets.filter((n) => n !== name),
                )
              }
            />
            {name}
          </label>
        ))}
      </div>
      {clips.length > 0 && (
        <div className="max-h-52 overflow-auto">
          {clips.map((c) => (
            <label className="block" key={c.id}>
              <input
                type="checkbox"
                checked={slots.some((s) => s.id === c.id)}
                onChange={(e) =>
                  setSlots(
                    e.target.checked
                      ? [...slots, { id: c.id, at: nextSlot(slots.length) }]
                      : slots.filter((s) => s.id !== c.id),
                  )
                }
              />
              成片 #{c.id} · {c.title}
            </label>
          ))}
        </div>
      )}
      {slots.map(({ id, at }) => (
        <label className="my-2 block" key={id}>
          成片 #{id} 投稿时间{" "}
          <input
            type="datetime-local"
            value={at}
            onChange={(e) =>
              setSlots(
                slots.map((s) =>
                  s.id === id ? { id, at: e.target.value } : s,
                ),
              )
            }
          />
        </label>
      ))}
      {!valid && <p>请按先后顺序设置未来时刻，每条至少相隔一分钟。</p>}
      {slots.length > 0 && (
        <ConfirmButton
          disabled={
            !valid || !targets.length || slots.length > 50 || targets.length > 8
          }
          title="确认到时自动投稿？"
          description={
            targets.join("、") +
            " · " +
            slots
              .map((s) => "#" + s.id + " " + s.at.replace("T", " "))
              .join("，")
          }
          onConfirm={async () => {
            const result = await send<number[]>(
              "/api/uploads/schedule",
              "POST",
              {
                clips: slots.map((s) => s.id),
                targets,
                times: slots.map((s) => new Date(s.at).toISOString()),
                confirm: true,
              },
            );
            setMessage("已预约 " + result.length + " 次投稿");
            setSlots([]);
            refresh();
          }}
        >
          确认排班
        </ConfirmButton>
      )}
    </details>
  );
}
