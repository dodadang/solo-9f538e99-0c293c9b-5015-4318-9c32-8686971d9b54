#!/usr/bin/env python3
"""紧凑留存（compact retention）端到端自测。

前提：服务已在 BASE 上运行，且数据卷目录可通过 DRILL_DATA_DIR 访问（默认
/data，docker compose 卷 drill-data 挂载点；裸跑默认 ./data）。

覆盖：
  1. 无 seed 的 compact 请求被 400 拒绝；
  2. compact=true 仍走完整 QUIC 实传（换路成功/断流失败两种），收齐且
     SHA-256 相符才登记，数据卷每场只新增一份 < 256 KiB 的 JSON 记录、
     没有任何样例正文落盘；
  3. 取回：头段/非对齐区间/末段/越界截断/404/422，以及每次取回 1 MiB
     生成预算（含跳过字节）；
  4. 与同 seed、同 size 的普通演练成品逐字节一致；
  5. 重启后仍能凭演练号取回任意合法区间（由 scripts/compact-restart-check.sh
     在重启前后分别调用本脚本的 --restart-before / --restart-after 阶段）。

用法: scripts/compact-e2e.py [--base http://127.0.0.1:8000]
                             [--data-dir /app/data]
                             [--restart-before FILE | --restart-after FILE]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.sample import generate_sample  # noqa: E402

BUDGET_FILE = 256 * 1024
MAX_FETCH = 32 * 1024
GEN_BUDGET = 1 << 20


def call(method: str, url: str, payload: dict | None = None, raw: bool = False):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, \
                body if raw else json.loads(body)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def check(cond: bool, msg: str) -> None:
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        raise SystemExit(f"FAILED: {msg}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--data-dir", default=os.environ.get("DRILL_DATA_DIR", "data"))
    ap.add_argument("--restart-before", metavar="FILE")
    ap.add_argument("--restart-after", metavar="FILE")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    data_dir = os.path.abspath(args.data_dir)

    if args.restart_after:
        return restart_after(base, data_dir, args.restart_after)

    # ---- 1. compact without seed is rejected --------------------------------
    print("== compact 无 seed 必须 400 ==")
    status, _, _ = call("POST", f"{base}/api/drill",
                        {"size": 100_000, "compact": True})
    check(status == 400, f"compact 无 seed 返回 400（实际 {status}）")

    # ---- 2. compact drills over real QUIC ------------------------------------
    print("== compact 演练（QUIC 实传、不落盘、SHA 相符才登记） ==")
    seed, size = 4242, 300_000
    drill_ids: list[str] = []
    for cut in ("none", "up"):
        status, _, r = call("POST", f"{base}/api/drill", {
            "size": size, "seed": seed, "backup_cut": cut,
            "compact": True, "pace_ms": 0,
        })
        check(status == 200, f"backup_cut={cut} 演练完成")
        check(r["file"]["sha256_match"], "服务端 SHA-256 与客户端一致")
        check(r["file"]["saved_to"] is None, "样例正文没有 saved_to 路径")
        check(r["retention"]["body_stored_on_disk"] is False, "正文不落盘")
        check(r["retention"]["registered"] is True, "收齐且相符后已登记")
        check(isinstance(r["retention"]["record_bytes"], int)
              and r["retention"]["record_bytes"] <= BUDGET_FILE,
              f"记录 {r['retention']['record_bytes']} B ≤ 256 KiB")
        drill_ids.append(r["drill_id"])
    did = drill_ids[0]

    # volume inspection: exactly one tiny JSON per compact drill, no .bin body
    records = glob.glob(os.path.join(args.data_dir, "compact", "*.json"))
    mine = [p for p in records if os.path.basename(p)[:-5] in drill_ids]
    check(len(mine) == len(drill_ids),
          f"数据卷 compact/ 下每场一份记录（{len(mine)}/{len(drill_ids)}）")
    for p in mine:
        check(os.path.getsize(p) <= BUDGET_FILE, f"{os.path.basename(p)} ≤ 256 KiB")
    stray = glob.glob(os.path.join(args.data_dir, f"drill-{did}.bin"))
    check(not stray, f"紧凑演练 {did} 没有正文文件落盘")

    # ---- 3. retrieval ----------------------------------------------------------
    print("== 按区间取回（偏移/长度/预算/响应头） ==")
    ref = generate_sample(seed, size)

    def fetch(offset: int, length: int):
        status, headers, body = call(
            "GET", f"{base}/api/drills/{did}/body?offset={offset}&length={length}",
            raw=True)
        return status, headers, body

    status, h, body = fetch(0, 32768)
    check(status == 200 and body == ref[:32768], "头段 32 KiB 与生成器逐字节一致")
    check(int(h["x-content-bytes"]) == 32768, "X-Content-Bytes=32768")
    check(int(h["x-generated-bytes"]) == 32768, "X-Generated-Bytes 含实际生成量")

    status, h, body = fetch(7, 13)
    check(status == 200 and body == ref[7:20], "非对齐区间 (7,13) 正确")
    check(int(h["x-generated-bytes"]) == 20 and int(h["x-skipped-bytes"]) == 7,
          "跳过的 7 字节计入 X-Generated-Bytes")

    tail_off = size - MAX_FETCH
    status, h, body = fetch(tail_off, MAX_FETCH)
    check(status == 200 and body == ref[tail_off:], "末段 32 KiB 正确")
    check(int(h["x-generated-bytes"]) == size,
          f"取末段需从头生成 {size} 字节（跳过字节计入）")

    status, _, body = fetch(size - 10, MAX_FETCH)
    check(status == 200 and len(body) == 10, "越过 EOF 的长度被截断为 10 字节")

    status, _, _ = fetch(size, 10)
    check(status == 400, "offset == size 返回 400")
    status, _, _ = fetch(0, MAX_FETCH + 1)
    check(status == 422, "length > 32 KiB 返回 422")
    status, _, _ = call("GET", f"{base}/api/drills/000000000000/body?offset=0&length=1",
                        raw=True)
    check(status == 404, "未知演练号返回 404")

    # 1 MiB generation budget: pick an offset just past the budget
    deep_seed, deep_size = 11, 4_000_000
    _, _, r = call("POST", f"{base}/api/drill", {
        "size": deep_size, "seed": deep_seed, "compact": True, "pace_ms": 0})
    check(r["retention"]["registered"], "4 MiB 紧凑演练已登记")
    deep_id = r["drill_id"]
    deep_ref = generate_sample(deep_seed, deep_size)
    ok_off = GEN_BUDGET - MAX_FETCH - 4
    status, h, body = call("GET",
        f"{base}/api/drills/{deep_id}/body?offset={ok_off}&length={MAX_FETCH}",
        raw=True)
    check(status == 200 and body == deep_ref[ok_off:ok_off + MAX_FETCH],
          "预算边界内的深区间可取回且字节正确")
    check(int(h["x-generated-bytes"]) <= GEN_BUDGET, "生成量不超过 1 MiB")
    status, _, _ = call("GET",
        f"{base}/api/drills/{deep_id}/body?offset={GEN_BUDGET}&length=1", raw=True)
    check(status == 400, "超过 1 MiB 生成预算的取回返回 400")

    # ---- 4. parity with a normal drill of the same (seed, size) ---------------
    print("== 与普通演练成品一致性 ==")
    _, _, normal = call("POST", f"{base}/api/drill", {
        "size": size, "seed": seed, "backup_cut": "none", "pace_ms": 0})
    normal_file = normal["file"]["saved_to"]
    check(normal_file and os.path.exists(normal_file), "普通演练照常保存成品")
    saved = open(normal_file, "rb").read()
    check(saved == ref, "普通演练成品与统一生成器一致")
    status, _, body = fetch(size // 2, MAX_FETCH)
    check(body == saved[size // 2:size // 2 + MAX_FETCH],
          "紧凑取回字节 == 同 seed/size 普通演练的对应区间")

    # ---- 5. restart handoff state ---------------------------------------------
    if args.restart_before:
        with open(args.restart_before, "w") as f:
            json.dump({"drill_id": did, "seed": seed, "size": size,
                       "tail_offset": tail_off}, f)
        print(f"重启前状态已写入 {args.restart_before}，重启服务后执行 --restart-after")
    print("compact-e2e 全部通过")


def restart_after(base: str, data_dir: str, state_file: str) -> None:
    state = json.load(open(state_file))
    print(f"== 重启后取回（演练 {state['drill_id']}） ==")
    ref = generate_sample(state["seed"], state["size"])
    did, off = state["drill_id"], state["tail_offset"]
    status, h, body = call("GET",
        f"{base}/api/drills/{did}/body?offset={off}&length={MAX_FETCH}", raw=True)
    check(status == 200, "重启后末段取回 200")
    check(body == ref[off:], "重启后末段字节与重启前/普通演练完全一致")
    check(int(h["x-generated-bytes"]) == state["size"], "响应给出实际生成量")
    # records still listed
    status, _, listing = call("GET", f"{base}/api/drills")
    ids = [d["drill_id"] for d in listing["drills"]]
    check(did in ids, "重启后演练仍在 /api/drills 清单中")
    # and no body file appeared for it after restart
    check(not os.path.exists(os.path.join(data_dir, f"drill-{did}.bin")),
          "重启后数据卷依旧没有该紧凑演练的正文文件")
    print("restart-after 全部通过")


if __name__ == "__main__":
    main()
