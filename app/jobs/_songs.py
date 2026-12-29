from pathlib import Path

from pydantic import BaseModel, Field

from app.jobs.contracts import JobData

SONG_ARCHIVE = "library_rebuild:singing:"


class SongTrack(BaseModel):
    """曲目时间分别以原场次和导出总集为起点。"""

    title: str
    source: str
    evidence: str
    start_s: float
    end_s: float
    collection_s: float


class SongExport(BaseModel):
    """持久化结果仅保存曲目与受控导出标识。"""

    session_id: int
    export_id: str = Field(pattern=r"^[0-9a-f]{32}-[1-9][0-9]*$")
    tracks: list[SongTrack]
    playlist: str
    missing_transcripts: int

    @classmethod
    def from_job(cls, job: JobData, job_id: str, attempt: int, dedup_key: str) -> "SongExport":
        """核实歌单与成功作业的场次、编号和代次一致。"""
        result = cls.model_validate(job["result"])
        if (
            job["type"] != "singing_stream"
            or job["status"] != "succeeded"
            or job["id"] != job_id
            or job["attempt"] != attempt
            or job["dedup_key"] != dedup_key
            or dedup_key != f"singing:{result.session_id}"
            or job["payload"].get("session_id") != result.session_id
            or result.export_id != f"{job_id}-{attempt}"
        ):
            raise ValueError("歌回导出记录不匹配")
        return result


class ArchivedSongExport(BaseModel):
    """重建后仅供内部定位，目录信息不进入歌单响应。"""

    export: SongExport
    clips: Path
    physical_session: int = Field(gt=0)
    updated_at: str

    @property
    def key(self) -> str:
        return f"{SONG_ARCHIVE}{self.export.session_id}:{self.export.export_id.split('-')[0]}"
