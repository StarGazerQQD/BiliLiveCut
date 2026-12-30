import { useEffect, useState } from "react";
import { api, send, type Schemas } from "@/api/client";
import { Button } from "@/components/ui/button";
import { ConfirmButton } from "@/components/workbench";

type Clip = Schemas["ClipItem"];
type Slot = { id: number; at: string };
const timeError = "请按先后顺序设置未来时刻，每条至少相隔一分钟。";
const windowLimit = Date.UTC(10000, 0, 1) - 15 * 60000;

function localMinute(d: Date) {
  if (!Number.isFinite(d.getTime()) || d.getFullYear() > 9999) return "";
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16);
}

function nextSlot(slots: Slot[]) {
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  tomorrow.setHours(12, 0, 0, 0);
  const earliest = Math.max(
    tomorrow.getTime(),
    ...slots
      .map(({ at }) => new Date(at).getTime())
      .filter(Number.isFinite)
      .map((t) => t + 60000),
  );
  const choice = new Date(earliest);
  for (const hour of [12, 18, 21]) {
    choice.setHours(hour, 0, 0, 0);
    if (choice.getTime() >= earliest) return localMinute(choice);
  }
  choice.setDate(choice.getDate() + 1);
  choice.setHours(12, 0, 0, 0);
  return localMinute(choice);
}

function utcOffset(d: Date) {
  const offset = -d.getTimezoneOffset();
  const minutes = Math.abs(offset);
  return (
    "UTC" +
    (offset < 0 ? "-" : "+") +
    String(Math.floor(minutes / 60)).padStart(2, "0") +
    ":" +
    String(minutes % 60).padStart(2, "0")
  );
}

function validSlots(slots: Slot[], now: number) {
  return slots.every(({ at }, i) => {
    const date = new Date(at);
    return (
      date.getTime() > now &&
      date.getTime() < windowLimit &&
      localMinute(date) === at &&
      (!i || date.getTime() - new Date(slots[i - 1].at).getTime() >= 60000)
    );
  });
}

export function PublishSchedule({ refresh }: { refresh: () => void }) {
  const [clips, setClips] = useState<Clip[]>([]);
  const [platforms, setPlatforms] = useState<string[]>([]);
  const [targets, setTargets] = useState<string[]>([]);
  const [slots, setSlots] = useState<Slot[]>([]);
  const [message, setMessage] = useState("");
  const [session, setSession] = useState("");
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now);
  const first = new Date(slots[0]?.at ?? "").getTime();
  useEffect(() => {
    if (!Number.isFinite(first) || first <= now) return;
    const update = () => setNow(Date.now());
    const timer = window.setTimeout(
      update,
      Math.min(first - Date.now(), 3600000),
    );
    window.addEventListener("focus", update);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", update);
    };
  }, [first, now]);

  function editSlots(next: Slot[]) {
    setNow(Date.now());
    setSlots(next);
  }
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
      setClips(options.filter((c) => c.status !== "rejected"));
      if (!names.length) setMessage("请先启用 biliup 或投稿插件");
      else if (!options.length) setMessage("未找到成片");
    } catch (e) {
      setMessage(e instanceof Error ? e.message : "加载失败");
    } finally {
      setBusy(false);
    }
  }
  const valid = validSlots(slots, now);
  const displayed = slots.map(({ at }) => new Date(at));
  return (
    <details className="rounded-lg border p-4">
      <summary className="cursor-pointer font-medium">错峰投稿</summary>
      <p>
        按选择顺序从明天开始排班，使用浏览器本地时区（当前{" "}
        {utcOffset(new Date(now))}）。请先核对自动上传和直播间授权。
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
                  editSlots(
                    e.target.checked
                      ? [...slots, { id: c.id, at: nextSlot(slots) }]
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
              editSlots(
                slots.map((s) =>
                  s.id === id ? { id, at: e.target.value } : s,
                ),
              )
            }
          />
        </label>
      ))}
      {!valid && <p>{timeError}</p>}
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
              .map(
                (s, index) =>
                  "#" +
                  s.id +
                  " " +
                  s.at.replace("T", " ") +
                  " " +
                  utcOffset(displayed[index]),
              )
              .join("，")
          }
          onConfirm={async () => {
            const current = Date.now();
            if (!validSlots(slots, current)) {
              setNow(current);
              throw new Error(timeError);
            }
            if (
              slots.some(
                (s, i) => new Date(s.at).getTime() !== displayed[i].getTime(),
              )
            ) {
              setNow(current);
              throw new Error("本地时区已改变，请核对新的预约时刻后再次确认。");
            }
            const result = await send<number[]>(
              "/api/uploads/schedule",
              "POST",
              {
                clips: slots.map((s) => s.id),
                targets,
                times: displayed.map((date) => date.toISOString()),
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
