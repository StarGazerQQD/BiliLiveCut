import { useSyncExternalStore } from "react";
import { api, upload, type Row } from "@/api/client";
import { obj, rows, number } from "@/lib/data";

export interface ImportItem {
  declaration: Row;
  record?: Row;
  video?: File;
  comments?: File;
  videos?: File[];
  tracks?: File[];
  submitted?: boolean;
}

export interface ImportProgress {
  busy: boolean;
  step: string;
  percent: number;
  error: string;
  recordId: string;
  position: number;
  total: number;
}
let state: ImportProgress = {
  busy: false,
  step: "",
  percent: 0,
  error: "",
  recordId: "",
  position: 0,
  total: 0,
};
let controller: AbortController | null = null;
const listeners = new Set<() => void>();
function update(value: Partial<ImportProgress>) {
  state = { ...state, ...value };
  listeners.forEach((listener) => listener());
}
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
export const useImportProgress = () =>
  useSyncExternalStore(subscribe, () => state);
export const cancelImportUpload = () => controller?.abort();

/** Upload a batch serially, retaining each acknowledged file and submitted job. */
export async function runImportBatch(
  items: ImportItem[],
  onItem: (index: number, item: ImportItem) => void,
): Promise<void> {
  if (state.busy) throw new Error("已有上传正在进行");
  controller = new AbortController();
  const signal = controller.signal;
  update({
    busy: true,
    step: "正在登记导入",
    percent: 0,
    error: "",
    recordId: "",
    position: 0,
    total: items.length,
  });
  try {
    for (const [index, item] of items.entries()) {
      if (item.submitted) continue;
      if (signal.aborted) throw new DOMException("上传已停止", "AbortError");
      update({
        position: index + 1,
        percent: 0,
        step: "正在登记导入",
        recordId: String(item.record?.id || ""),
      });
      await submitImport(item, signal, (next) => onItem(index, next));
    }
    update({ step: "已提交后台预处理", error: "" });
  } catch (error) {
    const message =
      error instanceof DOMException && error.name === "AbortError"
        ? "上传已停止，已上传文件保留，可继续剩余队列。"
        : error instanceof Error
          ? error.message
          : "导入失败";
    update({ error: message });
    throw error;
  } finally {
    controller = null;
    update({ busy: false });
  }
}

const chunkSize = 8 * 1024 ** 2;

export function pendingFiles(record: Row, kind: "video" | "comments") {
  if (record[`${kind}_uploaded`]) return [];
  return [record, ...rows(record.extra_parts)].flatMap((part, index) => {
    const key = index ? `${kind}_${index}` : kind;
    const name = part[`${kind}_name`];
    const receipt = obj(obj(record.receipts)[key]);
    if (!name || (receipt.total && receipt.received === receipt.total))
      return [];
    return [{ index, name: String(name), key, receipt }];
  });
}

async function checkPrefix(file: File, receipt: Row, signal: AbortSignal) {
  const received = number(receipt.received);
  if (!received) return;
  if (
    receipt.total !== file.size ||
    receipt.modified !== file.lastModified ||
    received >= file.size ||
    received % chunkSize
  )
    throw new Error("文件已变化，请选择原文件");
  const { sha256 } = await import("@noble/hashes/sha2.js");
  const { bytesToHex } = await import("@noble/hashes/utils.js");
  let digest: Uint8Array = new Uint8Array();
  for (let pos = 0; pos < received; pos += chunkSize) {
    signal.throwIfAborted();
    update({
      step: "正在核对已上传内容",
      percent: Math.round((pos * 100) / received),
    });
    const bytes = new Uint8Array(
      await file.slice(pos, pos + chunkSize).arrayBuffer(),
    );
    digest = sha256.create().update(digest).update(bytes).digest();
  }
  if (bytesToHex(digest) !== receipt.chain)
    throw new Error("已上传部分与所选文件内容不同，请选择原文件");
}

async function submitImport(
  item: ImportItem,
  signal: AbortSignal,
  onItem: (item: ImportItem) => void,
): Promise<void> {
  const { declaration, video, comments } = item;
  let current = item.record;
  if (current?.id) {
    const id = current.id;
    const listing = obj(await api("/api/recording-imports", { signal }));
    current = rows(listing.imports).find((record) => record.id === id);
    if (!current) throw new Error("导入记录已不存在，请新建导入");
  } else
    current = obj(
      await api("/api/recording-imports", {
        method: "POST",
        body: JSON.stringify(declaration),
        signal,
      }),
    );
  update({ recordId: String(current.id) });
  onItem({ ...item, record: current });
  for (const [kind, files] of [
    ["video", item.videos ?? [video]],
    ["comments", item.tracks ?? [comments]],
  ] as const) {
    for (const { index, name, key, receipt } of pendingFiles(current, kind)) {
      if (signal.aborted) throw new DOMException("上传已停止", "AbortError");
      const file = files.find((f) => f?.name === name);
      if (!file) throw new Error(`请重新选择 ${name}`);
      const path = `/api/recording-imports/${encodeURIComponent(String(current.id))}/files/${kind}`;
      const params = new URLSearchParams();
      if (index) params.set("index", String(index));
      const link = kind === "video" && !!current.hardlink;
      const chunked = kind === "video" && !link && file.size > chunkSize;
      if (link || chunked) {
        params.set("total", String(file.size));
        params.set("modified", String(file.lastModified));
      }
      await checkPrefix(file, receipt, signal);
      let pos = number(receipt.received);
      while (pos < file.size) {
        signal.throwIfAborted();
        const end = chunked ? Math.min(pos + chunkSize, file.size) : file.size;
        if (chunked) params.set("offset", String(pos));
        const data = link ? new Blob() : chunked ? file.slice(pos, end) : file;
        update({
          step:
            (link
              ? "正在关联 "
              : kind === "video"
                ? "正在上传视频 "
                : "正在上传弹幕 ") + name,
          percent: Math.floor((pos * 100) / file.size),
        });
        const query = params.toString();
        const response: Row = obj(
          await upload(
            path + (query ? "?" + query : ""),
            data,
            (percent) =>
              update({
                percent: Math.round(
                  (pos * 100 + (end - pos) * percent) / file.size,
                ),
              }),
            signal,
          ),
        );
        const ack = obj(obj(response.receipts)[key]);
        if (
          (chunked || link || index || rows(current.extra_parts).length) &&
          (ack.received !== end || ack.total !== file.size)
        )
          throw new Error("服务端未确认文件进度，请继续上传");
        current = { ...current, ...response };
        onItem({ ...item, record: current });
        pos = end;
      }
    }
  }
  if (signal.aborted) throw new DOMException("上传已停止", "AbortError");
  update({ step: "正在提交预处理", percent: 100 });
  await api(
    `/api/recording-imports/${encodeURIComponent(String(current.id))}/start`,
    { method: "POST" },
  );
  onItem({ ...item, record: current, submitted: true });
}
