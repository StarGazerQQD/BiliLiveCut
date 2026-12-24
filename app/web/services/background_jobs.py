# ruff: noqa: D100
from fastapi import Request

from app.jobs.contracts import JobData
from app.jobs.manager import JobManager
from app.web.services.job_handlers import register_job_handlers
from app.web.services.review_workflow import review_actor


def job_for_viewer(job: JobData, request: Request) -> JobData:
    """仅在响应中裁剪审核员可见的结果，历史作业与管理员视图保持原样。"""
    result = job.get("result")
    if result is None or review_actor(request)[1] == "admin":
        return job
    visible = {
        key: value
        for key, value in result.items()
        if (key in {"candidate_id", "clip_id"} and type(value) is int) or (key == "version" and isinstance(value, str))
    }
    return {**job, "result": visible}


class WebJobManager(JobManager):
    """组合 Web 领域处理器；任务调度和持久化分别由基础模块负责。"""

    def __init__(self, max_concurrency: int = 2) -> None:
        super().__init__(max_concurrency=max_concurrency)
        register_job_handlers(self)


web_job_manager = WebJobManager()
