"""FastAPI front-end for the QUIC path-switch drill.

Open /docs and launch a drill with POST /api/drill.  The whole exercise runs
inside this service: a QUIC server (aioquic), two local UDP relay paths
(original A / backup B) and a QUIC client that uploads a sample file.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from .core import (
    COMPACT_FETCH_MAX_LENGTH,
    COMPACT_GENERATION_BUDGET,
    CompactGenerationLimit,
    DrillBusyError,
    DrillCore,
    DrillParams,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("drill.main")

core = DrillCore.from_env()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await core.start()
    logger.info("drill core up; swagger UI at /docs")
    yield
    await core.stop()


app = FastAPI(
    title="采集器上传换路演练 API",
    description=(
        "采集器经 QUIC 上传诊断文件的换路演练：两路本地 UDP 转发（原路 A / 备用路 B），"
        "收到半份文件时探测备用路（可模拟任一方向断流），探测期间原路照传；"
        "备用路送达后续正文并带回回执后、在文件收完前关闭原路；备用路不通则报告失败、"
        "原路传到结束。两种结果都沿用同一 QUIC 连接和同一上传流。\n\n"
        "紧凑留存（compact=true，需提供 seed）：样例正文不落盘，数据卷每场只新增一份"
        "不超过 256 KiB 的元数据记录；服务端收齐正文且 SHA-256 相符才登记。"
        "之后凭演练号、偏移、长度经 GET /api/drills/{drill_id}/body 取回二进制正文，"
        "重启后仍可读取任意合法区间，字节与同 seed、同 size 的普通演练完全一致；"
        "每次取回最多生成 1 MiB（定位时跳过的字节也计入）。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


class DrillRequest(BaseModel):
    size: int = Field(
        2_000_000, ge=65_536, le=32_000_000, description="样例文件大小（字节）"
    )
    chunk_size: int = Field(16_000, ge=1_000, le=64_000, description="每次写入的字节数")
    pace_ms: int = Field(20, ge=0, le=1_000, description="每块发送间隔毫秒数（演练节奏）")
    backup_cut: Literal["none", "up", "down"] = Field(
        "none",
        description="备用路断流方向：up=客户端→服务端，down=服务端→客户端，none=不断流",
    )
    probe_timeout_ms: int = Field(
        600, ge=100, le=10_000, description="备用路探测超时（毫秒）"
    )
    settle_ms: int = Field(
        100, ge=0, le=2_000, description="换路后、关原路前的稳定等待（毫秒）"
    )
    seed: int | None = Field(None, description="样例文件内容随机种子（可复现；紧凑留存必填）")
    overall_timeout_s: float = Field(30.0, ge=5.0, le=120.0, description="演练总超时（秒）")
    compact: bool = Field(
        False,
        description=(
            "紧凑留存：正文不落盘，仅登记 seed/size/SHA-256 元数据（每场在数据卷"
            "新增文件合计 ≤ 256 KiB），之后可凭演练号按区间取回正文"
        ),
    )


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/docs")


@app.get("/api/health")
async def health():
    return {"status": "ok", "docs": "/docs", "drill_endpoint": "POST /api/drill"}


@app.get("/api/paths")
async def paths():
    """两路 UDP 转发的实时状态与计数。"""
    return {
        "quic_server": core.quic_addr,
        "path_a_original": {"relay": core.relay_a_addr, **core.relay_a.stats()},
        "path_b_backup": {"relay": core.relay_b_addr, **core.relay_b.stats()},
        "drill_running": core.lock.locked(),
    }


@app.post("/api/drill")
async def run_drill(req: DrillRequest):
    """跑一次换路演练，返回换路结果、各路实收包数、关原路时已收字节数和成品 SHA-256。

    compact=true 时走 QUIC 实传的流程完全不变，仅留存方式不同：正文不落盘、
    收齐且 SHA-256 相符后登记一份紧凑元数据记录。
    """
    if req.compact and req.seed is None:
        raise HTTPException(
            status_code=400,
            detail="compact=true（紧凑留存）必须提供 seed，否则样例无法在取回时复现",
        )
    try:
        return await core.run_drill(DrillParams(**req.model_dump()))
    except DrillBusyError:
        raise HTTPException(status_code=409, detail="another drill is already running")


@app.get("/api/drills", summary="列出已登记的紧凑留存演练")
async def list_compact_drills():
    """紧凑留存演练清单（普通演练的成品文件不在此列）。"""
    records = core.compact_store.list_records()
    return {
        "count": len(records),
        "per_drill_volume_budget_bytes": 256 * 1024,
        "drills": [
            {
                "drill_id": r["drill_id"],
                "name": r.get("name"),
                "size": r["size"],
                "sha256": r["sha256"],
                "seed": r["seed"],
                "backup_cut": r.get("backup_cut"),
                "generator_scheme": r.get("generator_scheme"),
                "created_at": r.get("created_at"),
            }
            for r in records
        ],
    }


@app.get(
    "/api/drills/{drill_id}/body",
    summary="取回紧凑演练的二进制正文区间",
    response_class=Response,
    responses={
        200: {
            "content": {"application/octet-stream": {}},
            "description": "重新生成的样例正文区间（正文从未落盘）",
        }
    },
)
async def get_drill_body(
    drill_id: str,
    offset: int = Query(0, ge=0, description="起始偏移（字节）"),
    length: int = Query(
        ...,
        ge=1,
        le=COMPACT_FETCH_MAX_LENGTH,
        description=f"期望长度（字节），最多 {COMPACT_FETCH_MAX_LENGTH}（32 KiB）；越过文件末尾时截断",
    ),
):
    """凭演练号、偏移和长度取回紧凑演练的正文。

    服务端从 seed 重新生成样例：定位 offset 时跳过的字节同样计入每次取回
    1 MiB 的生成上限，超出则返回 400；实际生成量通过响应头 X-Generated-Bytes
    返回，实际返回字节数见 X-Content-Bytes。重启后任意合法区间仍可读取。
    """
    try:
        data, record, generated = core.retrieve_compact_body(drill_id, offset, length)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=(
                f"未找到紧凑留存演练 {drill_id}（普通演练的成品文件不提供按区间取回，"
                "可在数据卷直接读取）"
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except CompactGenerationLimit as exc:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{exc}；请减小 offset 或改取更靠前的区间"
                f"（生成预算 {COMPACT_GENERATION_BUDGET} 字节，含跳过前缀）"
            ),
        )
    headers = {
        "X-Drill-Id": record["drill_id"],
        "X-Sample-Size": str(record["size"]),
        "X-Offset": str(offset),
        "X-Content-Bytes": str(len(data)),
        "X-Generated-Bytes": str(generated),
        "X-Skipped-Bytes": str(max(0, generated - len(data))),
        "X-Generation-Budget-Bytes": str(COMPACT_GENERATION_BUDGET),
        "X-SHA256-Full": record["sha256"],
        "Content-Disposition": (
            f'attachment; filename="{record.get("name", drill_id + ".bin")}"'
        ),
    }
    return Response(content=data, media_type="application/octet-stream", headers=headers)
