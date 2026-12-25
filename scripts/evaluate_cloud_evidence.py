# ruff: noqa: D100
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from app.analysis.llm_providers import LLMProvider


class Finding(BaseModel):
    """可逐项核对归属、引用及图像的合成答案。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    winner: str | None
    evidence: str | None
    color: Literal["red", "blue", "green", "yellow"] | None


RULES = (
    "只根据所附原始材料总结指定场次。返回 JSON，winner 为该场获胜队名，evidence 为来源编号。"
    "材料未提及该场时两项都填 null。color 为所附色卡的英文颜色，无图时填 null。"
)
COLORS = ("red", "blue", "green", "yellow")


def fixture(index: int) -> tuple[dict[str, object], Finding]:
    """同一份合成赛程配三个可回答候选和一个无答案候选。"""
    number = (13, 27, 40, 410)[index]
    evidence = [
        {
            "id": f"E{i}",
            "transcript": f"第{i}场裁判宣布队伍{i + 3}获胜。",
            "chat": f"观众为第{i}场鼓掌，并等待下一轮公布结果。",
        }
        for i in range(1, 61)
    ]
    return {"candidate": f"第{number}场", "evidence": evidence}, Finding(
        winner=f"队伍{number + 3}" if number <= 60 else None,
        evidence=f"E{number}" if number <= 60 else None,
        color=None,
    )


def _color_card(color: str) -> bytes:
    """通过项目的 FFmpeg 生成固定尺寸的 RGB 色卡。"""
    from app.core.config import settings
    from app.core.process_control import run_cancellable

    if color not in COLORS:
        raise ValueError("未知评测色卡")
    result = run_cancellable(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=128x128,format=rgb24",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-c:v",
            "png",
            "-f",
            "image2pipe",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    if not isinstance(result.stdout, bytes) or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("FFmpeg 未返回 PNG 色卡")
    return result.stdout


def messages_for(
    route: LLMProvider, index: int, layout: str, card: bytes | None
) -> tuple[list[ChatCompletionMessageParam], Finding]:
    """保持两组的规则、材料、模式和输出预算相同。"""
    from app.analysis import llm

    payload, expected = fixture(index)
    schema = Finding.model_json_schema()
    if layout == "original":
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": llm.structured_system_prompt(RULES, schema)},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
        ]
    else:
        messages = llm.structured_messages(route, RULES, schema, payload)
    if card is not None:
        encoded = base64.b64encode(card).decode("ascii")
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "该候选的色卡。"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
                ],
            }
        )
        expected = expected.model_copy(update={"color": COLORS[index]})
    return messages, expected


def reserve(db: sqlite3.Connection, label: str, request_hash: str, max_requests: int) -> bool:
    """先占用一次持久额度；异常退出时同一条请求保留为未确认。"""
    with db:
        db.execute("BEGIN IMMEDIATE")
        found = db.execute("SELECT digest FROM requests WHERE label=?", (label,)).fetchone()
        if found is not None:
            if found[0] != request_hash:
                raise ValueError("已有评测输入或路由已改变，不能混合比较。")
            return False
        if db.execute("SELECT count(*) FROM requests").fetchone()[0] >= max_requests:
            raise ValueError("已达到真实请求额度，停止发送。")
        db.execute("INSERT INTO requests(label,digest) VALUES(?,?)", (label, request_hash))
        return True


def summary(db: sqlite3.Connection) -> dict[str, object]:
    """分别统计已核对的答案、完整用量与尚未返回的请求。"""
    rows = db.execute("SELECT label,result FROM requests ORDER BY rowid").fetchall()
    groups: dict[str, list[dict[str, object]]] = {}
    for label, data in rows:
        groups.setdefault(label.rsplit("/", 1)[0], []).append(json.loads(data) if data else {})
    result: dict[str, object] = {}
    for group, records in groups.items():
        receipts = [r["usage"] for r in records if r.get("usage")]
        splits = [
            u
            for u in receipts
            if u["prompt_cache_hit_tokens"] is not None and u["prompt_cache_miss_tokens"] is not None
        ]
        hit = sum(u["prompt_cache_hit_tokens"] for u in splits)
        miss = sum(u["prompt_cache_miss_tokens"] for u in splits)
        costs = [u["estimated_cost_usd"] for u in receipts if u["estimated_cost_usd"] is not None]
        passed = sum(r.get("verified") is True for r in records)
        errors = [r.get("http_status") or r.get("failure") for r in records if r.get("http_status") or r.get("failure")]
        result[group] = {
            "requests": len(records),
            "verified": passed,
            "verified_rate": passed / len(records),
            "invalid_outputs": sum(r.get("invalid_output") is True for r in records),
            "incorrect_attribution": sum(r.get("incorrect_attribution") is True for r in records),
            "abstained_on_answerable": sum(r.get("abstained") is True for r in records),
            "valid_answers": sum("verified" in r for r in records),
            "errors": errors,
            "reported_hit_tokens": hit if splits else None,
            "reported_miss_tokens": miss if splits else None,
            "reported_cache_requests": len(splits),
            "cache_hit_ratio": hit / (hit + miss) if hit + miss else None,
            "miss_tokens_per_verified": miss / passed if passed and len(splits) == len(records) else None,
            "cost_coverage": len(costs),
            "estimated_usd_per_verified": sum(costs) / passed if passed and len(costs) == len(records) else None,
        }
    return {"reserved_requests": len(rows), "unconfirmed": sum(data is None for _, data in rows), "groups": result}


async def compare(db: sqlite3.Connection, route: LLMProvider, limit: int, rates: list[float] | None) -> None:
    """预先登记每次收费请求，只发送合成数据，遇到传输错误立即停止。"""
    import httpx
    from openai import APIConnectionError, APIStatusError

    from app.analysis import llm
    from app.analysis.cloud_evidence import can_receive_frames
    from app.core.config import settings
    from app.core.model_network import model_proxy
    from app.models.capacity import output_arguments, output_budget

    # 先确认所有视觉输入可用，避免在色卡生成失败前已产生文本请求费用。
    cards = [await asyncio.to_thread(_color_card, color) for color in COLORS] if can_receive_frames(route) else []
    for index in range(len(COLORS)):
        for card in (None, cards[index]) if cards else (None,):
            for layout in ("original", "shared") if index % 2 == 0 else ("shared", "original"):
                messages, expected = messages_for(route, index, layout, card)
                label = f"{layout}/{'vision' if card is not None else 'text'}/{index}"
                response_format = {"type": "json_object"}
                output = output_budget(route, 512, messages, response_format)
                identity = [route.id, route.model, messages, output_arguments(route, output), rates]
                digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
                if route.authorize is not None:
                    route.authorize()
                if llm._daily_budget() > 0 and llm._today_spend() >= llm._daily_budget():
                    raise ValueError("已达应用每日预算，停止评测。")
                proxy = model_proxy(route.base_url, settings)
                if not reserve(db, label, digest, limit):
                    continue
                report: dict[str, object] = {"model": route.model, "started": datetime.now(UTC).isoformat()}
                try:
                    raw = await llm._fetch_structured_response(
                        route, messages, response_format, output, 45, llm._low_reasoning_options(route) or None, proxy
                    )
                except APIStatusError as exc:
                    report["http_status"] = exc.status_code
                except (APIConnectionError, httpx.HTTPError):
                    report["failure"] = "connection_error"
                except llm._StructuredFailure as exc:
                    report["failure"] = exc.code
                else:
                    pricing = (
                        replace(
                            route,
                            price_cached_input_per_m=rates[0],
                            price_input_per_m=rates[1],
                            price_output_per_m=rates[2],
                        )
                        if rates
                        else route
                    )
                    usage = llm._reported_usage(pricing, raw)
                    report["usage"] = usage.model_dump(mode="json")
                    report["model_reported"] = raw.get("model")
                    llm._account_usage(route, usage)
                    choice = llm._first_choice(raw)
                    message = llm._field(choice, "message")
                    if (
                        llm._field(choice, "finish_reason") != "stop"
                        or llm._field(message, "refusal")
                        or llm._field(message, "tool_calls")
                    ):
                        report["invalid_output"] = True
                    else:
                        try:
                            finding = Finding.model_validate_json(llm._extract_text(raw))
                        except ValidationError:
                            report["invalid_output"] = True
                        else:
                            report["verified"] = finding == expected
                            report["abstained"] = (
                                expected.winner is not None and finding.winner is None and finding.evidence is None
                            )
                            report["incorrect_attribution"] = not report["abstained"] and (
                                finding.evidence,
                                finding.winner,
                            ) != (expected.evidence, expected.winner)
                with db:
                    db.execute("UPDATE requests SET result=? WHERE label=?", (json.dumps(report), label))
                if report.get("http_status") or report.get("failure"):
                    return
        if index == 1:
            await asyncio.sleep(5)


def main() -> int:
    """用相同合成候选比较两种布局，保留每次请求的费用与核验覆盖率。"""
    parser = argparse.ArgumentParser(description="DeepSeek 合成素材配对评估")
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--run", action="store_true", help="通过当前已启用的官方分析路由发送请求")
    parser.add_argument("--max-requests", type=int, default=16, choices=range(1, 129), metavar="1..128")
    parser.add_argument(
        "--usd-per-million",
        nargs=3,
        type=float,
        metavar=("HIT", "MISS", "OUTPUT"),
        help="本次经核实的美元每百万 token 费率，留空使用路由配置",
    )
    args = parser.parse_args()
    if args.usd_per_million and any(not 0 <= rate < float("inf") for rate in args.usd_per_million):
        parser.error("费率需要有限非负数")
    if not args.run and not args.ledger.is_file():
        parser.error("评测账本尚不存在")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    with closing(sqlite3.connect(args.ledger)) as db:
        if args.run:
            from app.analysis.cloud_evidence import can_receive_frames
            from app.analysis.llm_providers import active_providers
            from app.models.contracts import DEEPSEEK_SEARCH_BASE_URLS

            routes = [
                r
                for r in active_providers("analysis")
                if r.base_url.rstrip("/").casefold() in DEEPSEEK_SEARCH_BASE_URLS
            ]
            if not routes:
                parser.error("当前应用没有启用官方 DeepSeek 分析路由")
            db.execute("CREATE TABLE IF NOT EXISTS requests(label TEXT PRIMARY KEY,digest TEXT NOT NULL,result TEXT)")
            route = next((item for item in routes if can_receive_frames(item)), routes[0])
            planned = 16 if can_receive_frames(route) else 8
            if args.max_requests < planned:
                parser.error(f"所选路由的完整合成对照需要 {planned} 次请求")
            asyncio.run(compare(db, route, args.max_requests, args.usd_per_million))
        result = summary(db)
        if args.run:
            result.update(planned_requests=planned, vision_supported=can_receive_frames(route))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.run and (
            result["reserved_requests"] != planned
            or result["unconfirmed"]
            or any(g["errors"] for g in result["groups"].values())
        ):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
