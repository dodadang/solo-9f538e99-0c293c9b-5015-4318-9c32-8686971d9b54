# 采集器上传换路演练（FastAPI + aioquic）

采集器上传诊断文件时，值班员需要确认**备用出口能否接手**。本服务用 FastAPI + aioquic
搭了一个可反复执行的演练：客户端经**两路本地 UDP 转发**（原路 A / 备用路 B）向
QUIC 服务端实传一个样例文件，在**同一 QUIC 连接、同一上传流**上演练"收到半份 →
探测备用路 → 换路 → 收完前关原路"的完整过程；备用路可模拟**任一方向断流**，不通则
报告失败、原路传到结束。

## 快速开始

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000/docs ，对 POST /api/drill 点 "Try it out" 发起演练
```

本地裸跑（Python 3.11+）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 演练过程（与实现对应）

1. 客户端经**转发路 A** 与 QUIC 服务端握手，在一条双向流（上传流）上发送
   `JSON 头 + 文件正文`，末尾 FIN；
2. 服务端实收**半个文件**时触发换路：客户端把备用路 B 登记为连接的第二条
   network path，aioquic 自动向 B 发 `PATH_CHALLENGE` 探测——**探测期间正文
   继续走路 A**（`backup_cut=up|down` 时 B 路对应方向被中继丢弃）；
3. B 路验证通过（`PATH_RESPONSE` 回来）后，客户端把 B 提升为当前路径：后续正文
   经 B 送达、回执（ACK 及最终回执）经 B 带回；确认"B 路已送正文且已带回回执"后、
   **在文件收完前**切断路 A，剩余部分全部走 B；
4. B 路不通（探测超时）→ 报告失败，文件由路 A 传到结束；
5. 服务端收齐后在**同一上传流**上回送 JSON 回执（字节数、SHA-256、服务端视角的
   分路统计）。

## API

- `POST /api/drill` — 跑一次演练。参数：
  `size`（文件大小）、`chunk_size`、`pace_ms`（发送节奏）、
  `backup_cut`（`none|up|down`，备用路断流方向）、`probe_timeout_ms`、
  `settle_ms`、`seed`（内容可复现）、`compact`（紧凑留存，见下）。
- `GET /api/drills` — 已登记的紧凑留存演练清单。
- `GET /api/drills/{drill_id}/body?offset=&length=` — 按区间取回紧凑演练的
  二进制正文（`application/octet-stream`，`length` ≤ 32 KiB）。
- `GET /api/paths` — 两路转发的实时计数与断流状态。
- `GET /api/health` — 健康检查。

### 紧凑留存（compact retention）

值班员反复用固定 `seed` 试传诊断样例时，可在 `/docs` 的 `POST /api/drill`
勾选 `compact=true`（必须同时填 `seed`）。上传路径完全不变——**仍经 QUIC
实传**，半份触发换路、备用路探测/失败的整套流程与普通演练一致；区别只在
服务端的留存方式：

- 服务端**收齐正文且 SHA-256 与客户端声明值相符才登记**，否则什么都不写；
- **样例正文不落盘**：服务端只对流过的字节做增量哈希，不缓存正文；
- 每场演练在数据卷只新增一份 `compact/<drill_id>.json` 元数据记录
  （seed、size、SHA-256 等，约 350 字节，写入前按 **256 KiB/场** 预算拦截，
  原子 tmp+rename 发布）；
- 取回时凭**演练号、偏移、长度**调
  `GET /api/drills/{drill_id}/body`，服务端从 `seed` 重新生成正文，
  因此**重启后仍可读取任意合法区间**，且字节与相同 `seed`、`size` 的
  普通演练成品逐字节一致；
- 单次取回最多返回 **32 KiB**（越界自动截断）；为定位偏移而**跳过的样例
  字节也计入生成量**，每次取回最多生成 **1 MiB**，超出返回 400；
  实际生成量在响应头 `X-Generated-Bytes`、跳过量在 `X-Skipped-Bytes`、
  实际返回字节数在 `X-Content-Bytes` 给出。

为什么不能取回时直接再调一次 `randbytes`：CPython 的 `getrandbits(k)` 在
`k` 不是 32 的倍数时会重排状态字，连续的小 `randbytes` 调用无法复现一次
大 `randbytes(size)` 的字节流。`app/sample.py` 统一了普通/紧凑两种演练的
生成器——按 MT19937 的 32 位字小端拼接、末个残字取高位——与
`Random(seed).randbytes(size)` 逐字节等价（脚本中有全尺寸校验），并支持
从任意偏移流式再生。

普通演练（`compact=false`，默认）行为不变：成品文件照常保存到数据卷。

## 验证

```bash
scripts/e2e.sh                    # 依次跑：换路成功 / 上行断流 / 下行断流
scripts/compact-restart-check.sh  # 紧凑留存全量自测 + 重启后取末段校验
```

`compact-restart-check.sh` 会先跑 `scripts/compact-e2e.py` 的完整断言
（400/404/422、不落盘、256 KiB 预算、32 KiB 取回上限、1 MiB 生成预算、
与普通演练逐字节一致），再重启服务（检测到 docker compose 时用
`docker compose restart drill`，否则重启本机 uvicorn），最后凭演练号
取回末段并校验字节与重启前完全一致。

docker compose 部署下数据卷位于容器内，可在容器中执行同一脚本：

```bash
docker compose up --build -d
docker compose exec drill bash -lc \
  'PYTHON=python3 DRILL_DATA_DIR=/app/data scripts/compact-restart-check.sh'
```

返回要点：`switch_result`（success/failed/skipped）、`packets`（两路实收/丢弃包数）、
`bytes_received_when_path_a_closed`（关原路时已收字节数）、`file.sha256_*`（成品
SHA-256 及比对）、`connection`（两端 ODCID 一致证明同一连接、`upload_stream_id`）、
`body_bytes_via`、`endpoint_packets_received`、`timeline`（演练时间线）。

## 验证

```bash
scripts/e2e.sh            # 依次跑：换路成功 / 上行断流 / 下行断流
```

## 结构

```
app/
  main.py        FastAPI 入口（/docs、/api/drill、/api/drills、按区间取回）
  core.py        演练编排：半份触发、探测、换路、关原路、结果汇总、紧凑取回
  quic_parts.py  QUIC 客户端/服务端协议（aioquic），路径登记/提升
  relay.py       UDP 转发中继，支持单向断流与包计数
  sample.py      可复现样例生成器：与 randbytes 等价，支持任意偏移流式再生
  compact.py     紧凑留存记录存储（256 KiB/场预算、原子写、重启可读）
  certs.py       启动时生成自签名证书
scripts/
  e2e.sh                         换路演练端到端验证
  compact-e2e.py                 紧凑留存全量断言
  compact-restart-check.sh       紧凑留存 + 重启后取末段自测
```

说明：aioquic 暂无客户端主动换路的公开 API，实现中使用了其 RFC 9000 路径管理机制
的内部接口（`_network_paths`，代码中有标注），语义与真实 QUIC 连接迁移一致。
