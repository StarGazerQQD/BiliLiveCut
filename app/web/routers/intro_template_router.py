"""片头/片尾模板 API 路由P1.2)。

CRUD 管理片头/片尾文字模板,支持变量替换。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from sqlmodel import select as _sql_select

from app.db.entities import IntroTemplate
from app.db.session import get_session
from app.web.template_contracts import IntroTemplateUpdate

router = APIRouter(prefix="/api/intro-templates", tags=["intro_templates"])

ALLOWED_KEYS = {
    "name",
    "is_default",
    "intro_enabled",
    "intro_text",
    "intro_duration_s",
    "intro_font_name",
    "intro_font_size",
    "intro_font_color",
    "intro_bg_color",
    "outro_enabled",
    "outro_text",
    "outro_duration_s",
    "outro_font_name",
    "outro_font_size",
    "outro_font_color",
    "outro_bg_color",
}

from app.web.contracts import (  # noqa: E402
    StatusResponse,
    TemplateCreatedResponse,
    TemplateDetailResponse,
)


@router.get("", response_model=list[TemplateDetailResponse])
def list_templates(request: Request) -> list[dict[str, object]]:
    """列出所有片头/片尾模板。"""
    with get_session() as db:
        templates = db.exec(_sql_select(IntroTemplate).order_by(IntroTemplate.id)).all()
        return [
            {
                "id": t.id,
                "name": t.name,
                "is_default": t.is_default,
                "intro_enabled": t.intro_enabled,
                "intro_text": t.intro_text,
                "intro_duration_s": t.intro_duration_s,
                "intro_font_name": t.intro_font_name,
                "intro_font_size": t.intro_font_size,
                "intro_font_color": t.intro_font_color,
                "intro_bg_color": t.intro_bg_color,
                "outro_enabled": t.outro_enabled,
                "outro_text": t.outro_text,
                "outro_duration_s": t.outro_duration_s,
                "outro_font_name": t.outro_font_name,
                "outro_font_size": t.outro_font_size,
                "outro_font_color": t.outro_font_color,
                "outro_bg_color": t.outro_bg_color,
            }
            for t in templates
        ]


@router.post("", response_model=TemplateCreatedResponse)
def create_template(request: Request) -> dict[str, object]:
    """创建默认片头/片尾模板。"""
    with get_session() as db:
        t = IntroTemplate(name="默认片头片尾")
        db.add(t)
        db.commit()
        db.refresh(t)
        return {"id": t.id, "name": t.name}


@router.get("/{template_id}", response_model=TemplateDetailResponse)
def get_template(template_id: int, request: Request) -> dict[str, object]:
    """获取模板详情。"""
    with get_session() as db:
        t = db.get(IntroTemplate, template_id)
        if not t:
            raise HTTPException(status_code=404, detail="模板不存在")
        return {k: getattr(t, k) for k in ALLOWED_KEYS if hasattr(t, k)} | {"id": t.id}


@router.put("/{template_id}", response_model=StatusResponse)
def update_template(template_id: int, body: IntroTemplateUpdate) -> dict[str, str]:
    """更新模板配置。"""
    changes = body.model_dump(exclude_unset=True)
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        t = db.get(IntroTemplate, template_id)
        if not t:
            raise HTTPException(status_code=404, detail="模板不存在")
        if changes.get("is_default") is True:
            for dt in db.exec(
                _sql_select(IntroTemplate).where(IntroTemplate.is_default == True)  # noqa: E712
            ).all():
                dt.is_default = False
                db.add(dt)
        for key, value in changes.items():
            setattr(t, key, value)
        db.add(t)
        db.commit()
    return {"status": "updated"}


@router.delete("/{template_id}", response_model=StatusResponse)
def delete_template(template_id: int, request: Request) -> dict[str, str]:
    """删除模板。"""
    with get_session() as db:
        t = db.get(IntroTemplate, template_id)
        if not t:
            raise HTTPException(status_code=404, detail="模板不存在")
        db.delete(t)
        db.commit()
    return {"status": "deleted"}
