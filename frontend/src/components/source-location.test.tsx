import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { SourceLocationButton } from "./source-location";

const span = {
  status: "located",
  source_start_s: 2.5,
  source_end_s: 4,
  session_start_s: 32.5,
  session_end_s: 34,
  segment_id: 2,
  file_name: "source.ts",
  media_url: "/api/sessions/1/segments/2/source",
};
const value = { session_id: 1, status: "located", spans: [span] };

it.each([
  [true, value],
  [false, { ...value, status: "ambiguous" }],
  [false, { ...value, spans: [{ ...span, source_start_s: null }] }],
  [false, { ...value, spans: [{ ...span, media_url: null }] }],
  [
    false,
    {
      ...value,
      spans: [{ ...span, media_url: "/api/sessions/9/segments/2/source" }],
    },
  ],
] as const)(
  "does not load inaccessible or unresolved source media",
  async (restricted, location) => {
    render(<SourceLocationButton value={location} restricted={restricted} />);
    await userEvent.click(screen.getByRole("button", { name: "原片定位" }));
    expect(screen.queryByLabelText("定位到原片")).toBeNull();
    if (restricted) expect(screen.getByText(/候选预览/)).toBeVisible();
  },
);

it("seeks on metadata and reports a media read error", async () => {
  render(<SourceLocationButton value={value} />);
  await userEvent.click(screen.getByRole("button", { name: "原片定位" }));
  const video = screen.getByLabelText("定位到原片") as HTMLVideoElement;
  Object.defineProperty(video, "duration", { value: 4 });
  fireEvent.loadedMetadata(video);
  expect(video.currentTime).toBe(2.5);
  fireEvent.error(video);
  expect(screen.getByRole("alert")).toHaveTextContent("原片无法播放");
});
