from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from app.analysis.audio import AudioFeatures
from app.analysis.transcript_windows import extract_transcript_window
from app.analysis.transcription.timing import sentences_from_payload
from app.db.entities import Transcript

_ANNOUNCE = re.compile(
    r"(?:下一首(?:歌)?(?:唱|是|来一首|给大家唱)?|接下来(?:给大家)?唱|给大家唱(?:一首)?|来一首)[\s：:，,]*[《「“]?([^》」”\r\n，。！？,!?《]{1,48})"
)
_MENTION = re.compile(r"《([^《》\r\n]{1,48})》|(?:歌名|正在唱)[：: ]+([^，。！？\r\n]{1,48})")


@dataclass(frozen=True, slots=True)
class Song:
    """一个连续素材区间内的候选曲目，时间为场次相对秒数。"""

    start: float
    end: float
    title: str
    source: str
    evidence: str


def _name(value: str) -> str:
    return " ".join("".join(c for c in value if not unicodedata.category(c).startswith("C")).split()).strip("《》 ")


def mention(text: str) -> str:
    """只读明确歌名提示，不将整条弹幕当成标题。"""
    match = _MENTION.search(text)
    return _name(match.group(1) or match.group(2)) if match else ""


@dataclass(slots=True)
class SingingEvidence:
    """从连续分段收集事件和能量，避免用口播候选时长限制歌曲。"""

    first: float
    last: float
    music: list[tuple[float, float, bool]] = field(default_factory=list)
    applause: list[tuple[float, float]] = field(default_factory=list)
    announcements: list[tuple[float, str]] = field(default_factory=list)
    silence: list[tuple[float, float]] = field(default_factory=list)

    def add(self, row: Transcript, offset: float, duration: float, audio: AudioFeatures | None) -> None:
        """保留原生事件范围，按词或句证据定位报幕。"""
        payload = json.loads(row.auxiliary_json or "{}")
        if not isinstance(payload, dict):
            raise ValueError("转写辅助证据格式无效")
        window = extract_transcript_window(
            row.final_text,
            row.words_json,
            start_s=0,
            end_s=duration,
            duration_s=duration,
            sentences=sentences_from_payload(payload),
        )
        parts: list[str] = []
        ends: list[float] = []
        last = -1.0
        for word in window.words:
            if float(word["start"]) - last > 1.5 and parts:
                parts.append("\n")
                ends.append(last)
            token = str(word["w"])
            boundary = (parts[-1][-1:] if parts else "") + token[:1]
            if len(boundary) == 2 and boundary.isascii() and boundary.isalnum():
                parts.append(" ")
                ends.append(last)
            parts.append(token)
            last = float(word["end"])
            ends.extend([last] * len(token))
        for match in _ANNOUNCE.finditer("".join(parts)):
            if name := _name(match.group(1)):
                self.announcements.append((offset + ends[match.end(1) - 1], name))
        for sentence in window.sentences:
            for match in _ANNOUNCE.finditer(sentence["text"]):
                if name := _name(match.group(1)):
                    if not any(
                        name == other and offset + sentence["start"] <= at <= offset + sentence["end"]
                        for at, other in self.announcements
                    ):
                        self.announcements.append((offset + sentence["end"], name))
        if audio is None or payload.get("sensevoice_status") in {"disabled", "unavailable"}:
            return
        # 数值稳定项使纯静音帧也有 1e-6 的原始 RMS，归一化后已无法识别。
        if audio.raw_rms_peak is not None and audio.raw_rms_peak <= 1.01e-6:
            self.silence.append((offset, offset + duration))
            return
        self.silence.extend((offset + a, offset + b) for a, b in audio.silences)
        events = payload.get("emotions")
        if not isinstance(events, list):
            return
        for event in events:
            if not isinstance(event, dict):
                continue
            start, end = event.get("start"), event.get("end")
            if (
                type(start) not in {float, int}
                or type(end) not in {float, int}
                or not math.isfinite(end)
                or not 0 <= start < end
                or start >= duration
            ):
                continue
            end = min(end, duration)
            kind = event.get("type")
            if kind == "applause":
                self.applause.append((offset + start, offset + end))
            elif kind in ("music", "singing"):
                left, right = audio.times.searchsorted([start, end])
                energy = audio.rms[left:right]
                if not energy.size or (energy > 0.08).mean() < 0.15:
                    continue
                self.music.append((offset + start, offset + end, kind == "singing"))

    def _name_for(self, start: float, end: float, comments: list[tuple[float, str]]) -> tuple[str, str]:
        matches = [(at, name) for at, name in self.announcements if start - 40 <= at <= min(end, start + 8)]
        if matches:
            return max(matches)[1], "报幕"
        names = Counter(title for at, title in comments if max(self.first, start - 8) <= at < end)
        if names:
            common = names.most_common(2)
            if len(common) == 1 or common[0][1] > common[1][1]:
                return common[0][0], "弹幕"
        return "未识别", "待确认"

    def detect(self, comments: list[tuple[float, str]]) -> list[Song]:
        """跨连续分段保留整曲，使用下一次报幕与停顿分曲并保留尾声。"""
        runs: list[tuple[float, float, bool]] = []
        self.announcements.sort()
        for start, end, singing in sorted(self.music):
            if runs:
                left, right, voice = runs[-1]
                announced = any(left + 20 < at <= start + 2 and at >= right - 10 for at, _ in self.announcements)
                pause = any(b - a >= 6 and a < start + 3 and b > right - 3 for a, b in self.silence)
                if start < right or (start <= right + 10 and not announced and not pause):
                    runs[-1] = (left, max(right, end), voice or singing)
                    continue
            runs.append((start, end, singing))
        # 报幕可能落在一个连续音乐窗口内部，用词尾或紧邻的停顿划分下一曲。
        pieces: list[tuple[float, float, bool]] = []
        for start, end, voice in runs:
            for at, _ in self.announcements:
                if not start + 30 <= at <= end - 30:
                    continue
                split = min(
                    (b for a, b in self.silence if b - a >= 0.5 and at <= b <= min(at + 3, end - 30)), default=at
                )
                pieces.append((start, split, any(v and a < split and b > start for a, b, v in self.music)))
                start = split
            pieces.append((start, end, voice and any(v and a < end and b > start for a, b, v in self.music)))
        songs: list[Song] = []
        for i, (start, end, voice) in enumerate(pieces):
            title, source = self._name_for(start, end, comments)
            if end - start < 30 or (not voice and source == "待确认" and end - start < 60):
                continue
            lower = songs[-1].end if songs else self.first
            upper = pieces[i + 1][0] if i + 1 < len(pieces) else self.last
            before = max(
                (b for a, b in self.silence if b - a >= 0.5 and start - 3 <= b <= start + 2), default=start - 1
            )
            after = min((a for a, b in self.silence if b - a >= 0.5 and end - 2 <= a <= end + 4), default=end + 1)
            tail = max((b for a, b in self.applause if end - 3 <= a <= end + 3 or a < end <= b), default=end)
            left = max(lower, min(start, before))
            right = min(upper, max(end, after, min(tail, end + 8)))
            songs.append(Song(left, right, title, source, "歌声标签" if voice else "音乐候选"))
        return songs
