from pydantic import BaseModel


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
    export_id: str
    tracks: list[SongTrack]
    playlist: str
    missing_transcripts: int
