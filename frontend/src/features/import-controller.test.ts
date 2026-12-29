import { beforeEach, expect, it, vi } from "vitest";
const client = vi.hoisted(() => ({ upload: vi.fn(), api: vi.fn() }));
vi.mock("@/api/client", () => client);
import {
  runImportBatch,
  cancelImportUpload,
  type ImportItem,
} from "./import-controller";
beforeEach(() => {
  client.api.mockReset();
  client.upload.mockReset();
});

it("checks the acknowledged prefix and resumes only the remaining bytes of a later part", async () => {
  const { sha256 } = await import("@noble/hashes/sha2.js");
  const { bytesToHex } = await import("@noble/hashes/utils.js");
  const bytes = new Uint8Array(8 * 1024 ** 2);
  const first = { received: 2, total: 2 };
  const next = {
    received: bytes.length,
    total: bytes.length + 1,
    modified: 50,
    chain: bytesToHex(sha256(bytes)),
  };
  const record = {
    id: "record",
    video_name: "1.mp4",
    extra_parts: [{ video_name: "2.mp4" }],
    receipts: { video: first, video_1: next },
  };
  client.api.mockResolvedValue({ imports: [record] });
  const file = () => new File([bytes, "x"], "2.mp4", { lastModified: 50 });
  const correct = file();
  bytes[10] = 1;
  const uploadItem = { declaration: {}, record, videos: [file()] };
  await expect(runImportBatch([uploadItem], vi.fn())).rejects.toThrow(
    "内容不同",
  );
  expect(client.upload).not.toHaveBeenCalled();
  client.upload.mockResolvedValue({
    ...record,
    video_uploaded: true,
    receipts: { video: first, video_1: { ...next, received: next.total } },
  });
  await runImportBatch([{ ...uploadItem, videos: [correct] }], vi.fn());
  expect(client.upload).toHaveBeenCalledTimes(1);
  const [path, blob] = client.upload.mock.calls[0];
  expect(path).toContain("index=1");
  expect(path).toContain("offset=8388608");
  expect(blob.size).toBe(1);
  expect(client.api.mock.calls.at(-1)?.[0]).toBe(
    "/api/recording-imports/record/start",
  );
});

it("keeps declared indices when resuming an older merge in reverse picker order", async () => {
  const record = {
    id: "older",
    video_name: "live_2.mp4",
    extra_parts: [{ video_name: "live.mp4" }],
  };
  const first = new File(["a"], record.video_name);
  const second = new File(["b"], record.extra_parts[0].video_name);
  const ack = { received: 1, total: 1 };
  client.api.mockResolvedValueOnce({ imports: [record] });
  client.upload
    .mockResolvedValueOnce({ ...record, receipts: { video: ack } })
    .mockResolvedValueOnce({
      ...record,
      receipts: { video: ack, video_1: ack },
      video_uploaded: true,
    });
  await runImportBatch(
    [{ declaration: {}, record, videos: [second, first] }],
    vi.fn(),
  );
  const path = "/api/recording-imports/older/files/video";
  expect(client.upload.mock.calls.map(([url]) => url)).toEqual([
    path,
    path + "?index=1",
  ]);
  expect(client.upload.mock.calls[0][1]).toBe(first);
  expect(client.upload.mock.calls[1][1]).toBe(second);
});

it("never submits a merged session on incomplete acknowledgements", async () => {
  const record = {
    id: "a",
    video_name: "a.mp4",
    extra_parts: [{ video_name: "b.mp4" }],
  };
  client.api.mockResolvedValueOnce(record);
  client.upload.mockResolvedValueOnce({ ...record, receipts: {} });
  await expect(
    runImportBatch(
      [{ declaration: {}, videos: [new File(["a"], "a.mp4")] }],
      vi.fn(),
    ),
  ).rejects.toThrow("未确认");
  expect(client.api).toHaveBeenCalledTimes(1);
});

it("links local videos using metadata without sending media bytes", async () => {
  const record = { id: "a", video_name: "a.mp4", hardlink: true };
  client.api.mockResolvedValueOnce(record);
  client.upload.mockResolvedValueOnce({
    ...record,
    receipts: { video: { total: 3, received: 3 } },
    video_uploaded: true,
  });
  await runImportBatch(
    [
      {
        declaration: {},
        video: new File(["abc"], "a.mp4", { lastModified: 17 }),
      },
    ],
    vi.fn(),
  );
  const [path, blob] = client.upload.mock.calls[0];
  expect(path).toContain("total=3&modified=17");
  expect(blob.size).toBe(0);
});
it("does not re-upload acknowledged files when resuming a record", async () => {
  const record = {
    id: "abc",
    title: "video",
    video_name: "test.mp4",
    video_uploaded: true,
    comments_name: null,
    sealed: false,
  };
  client.api
    .mockResolvedValueOnce({ imports: [record] })
    .mockResolvedValueOnce({});
  await runImportBatch(
    [
      {
        declaration: {},
        record: {
          id: "abc",
          title: "video",
          video_name: "test.mp4",
          video_uploaded: true,
          comments_name: null,
          sealed: false,
        },
        video: new File(["video"], "test.mp4"),
      },
    ],
    vi.fn(),
  );
  expect(client.upload).not.toHaveBeenCalled();
  expect(client.api.mock.calls.at(-1)).toEqual([
    "/api/recording-imports/abc/start",
    { method: "POST" },
  ]);
});

const item = (id: string): ImportItem => ({
  declaration: {
    request_id: id,
    video_name: `${id}.mp4`,
    comments_name: `${id}.xml`,
  },
  video: new File(["video"], `${id}.mp4`),
  comments: new File(["comments"], `${id}.xml`),
});
it("uploads sequentially and resumes only unfinished files and batches", async () => {
  let queue = [item("one"), item("two")];
  const records: Record<string, Record<string, unknown>> = {};
  const events: string[] = [];
  let fail = true;
  client.api.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path.endsWith("/start")) {
      events.push(path);
      return {};
    }
    if (options?.method === "POST") {
      const body = JSON.parse(String(options.body));
      return (records[body.request_id] ||= { ...body, id: body.request_id });
    }
    return { imports: Object.values(records) };
  });
  client.upload.mockImplementation(async (path: string) => {
    events.push(path);
    if (path.endsWith("two/files/comments") && fail) {
      fail = false;
      throw new Error("connection lost");
    }
    const [, , , id, , kind] = path.split("/");
    return (records[id] = { ...records[id], [`${kind}_uploaded`]: true });
  });
  const save = (index: number, next: ImportItem): void => {
    queue = queue.map((entry, i) => (i === index ? next : entry));
  };
  await expect(runImportBatch(queue, save)).rejects.toThrow("connection lost");
  expect(queue[0].submitted).toBe(true);
  expect(queue[1].record?.video_uploaded).toBe(true);
  await runImportBatch(queue, save);
  expect(queue.every((entry) => entry.submitted)).toBe(true);
  expect(events).toEqual([
    "/api/recording-imports/one/files/video",
    "/api/recording-imports/one/files/comments",
    "/api/recording-imports/one/start",
    "/api/recording-imports/two/files/video",
    "/api/recording-imports/two/files/comments",
    "/api/recording-imports/two/files/comments",
    "/api/recording-imports/two/start",
  ]);
});
it("stops the remaining queue and rejects a second concurrent batch", async () => {
  let release!: () => void;
  client.api.mockImplementation(async (_path: string, options: RequestInit) => {
    await new Promise<void>((resolve) => {
      release = resolve;
    });
    return { ...JSON.parse(String(options.body)), id: "one" };
  });
  const save = vi.fn();
  const pending = runImportBatch([item("one"), item("two")], save);
  await expect(runImportBatch([item("other")], vi.fn())).rejects.toThrow(
    "已有上传",
  );
  cancelImportUpload();
  release();
  await expect(pending).rejects.toThrow("上传已停止");
  expect(client.upload).not.toHaveBeenCalled();
  expect(client.api).toHaveBeenCalledTimes(1);
  expect(save.mock.calls[0][1].record.id).toBe("one");
});
it("reuses the declaration id after a lost creation response", async () => {
  const queue = [item("stable")];
  client.api.mockRejectedValueOnce(new Error("lost response"));
  await expect(runImportBatch(queue, vi.fn())).rejects.toThrow("lost response");
  client.api
    .mockResolvedValueOnce({
      id: "stable",
      video_uploaded: true,
      comments_uploaded: true,
    })
    .mockResolvedValueOnce({});
  await runImportBatch(queue, vi.fn());
  expect(client.api.mock.calls[0][1].body).toBe(
    client.api.mock.calls[1][1].body,
  );
  expect(client.upload).not.toHaveBeenCalled();
});
it("reconciles a lost upload acknowledgement before resuming", async () => {
  const record = {
    id: "abc",
    video_name: "abc.mp4",
    video_uploaded: true,
    comments_name: null,
  };
  client.api
    .mockResolvedValueOnce({ imports: [record] })
    .mockResolvedValueOnce({});
  await runImportBatch(
    [{ declaration: {}, record: { ...record, video_uploaded: false } }],
    vi.fn(),
  );
  expect(client.upload).not.toHaveBeenCalled();
});
