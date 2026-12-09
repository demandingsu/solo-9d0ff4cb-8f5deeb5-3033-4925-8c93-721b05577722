# 扭矩录波归档机（Torque Recorder Archive）

只读接收两款旧扭矩仪的录波包：两者共用同一魔数、且都未注明字节序。服务端对每个
上传包做**结构与 CRC32 校验**，再分别按**小端（LE）和大端（BE）**双解读，检查采样
时刻是否严格递增、扭矩是否在头部声明的量程内，最后统一归档为**注明字节序的小端新包**。

## 一、自定文件格式（见 `app/format.py` 顶部注释）

文件头 64 字节，全部 ASCII（与字节序无关）：

| 偏移 | 长度 | 字段 |
|---|---|---|
| 0 | 4 | 魔数 `TRQ1`（两款旧仪共用） |
| 4 | 4 | 字节序标记：旧包为空格 `    `（未注明），新包为 `LE  ` |
| 8 | 8 | 块数（8 位 ASCII 十进制） |
| 16 | 12 | 扭矩下限（带符号 ASCII，毫牛·米 mN·m） |
| 28 | 12 | 扭矩上限（带符号 ASCII，mN·m） |
| 52 | 8 | 文件头 CRC32（前 52 字节，8 位大写十六进制 ASCII） |

每个块：8 字节块长 + 8 字节采样数 + 8 字节**负载** CRC32 + 负载。
每条采样 16 字节：`u64 时刻(ns)` + `i32 扭矩(mN·m)` + `i32 保留(0)`。
**只有这 16 字节负载与字节序相关**，因此可对同一字节流做 LE/BE 双解读。

## 二、判定分支（全部由本地样例覆盖）

| 情形 | 判定 | 行为 |
|---|---|---|
| 仅一种读法合格 | `auto_le` / `auto_be` | 直接归档、开放下载 |
| 两种都合格且结果完全相同 | `auto_le` | 直接归档（统一小端） |
| 两种都合格但时刻/扭矩不同 | `ambiguous` | 显示**首处差异**，等待技师选 LE/BE，选定后才开放下载 |
| 两种读法都不合格 | `reject` | 拒收并报原因，上次好包仍可下载 |
| 坏魔数 / 块长错误 / 截断 / CRC 失败 | 结构错误 | 拒收并报具体原因，上次好包不受影响，随后仍可收好包 |

样例（`tests/samples/`，由 `scripts/make_samples.py` 生成）：
`01` 仅 LE 合格、`02` 仅 BE 合格、`03` 双合格且相同、`04` 双合格但不同（歧义）、
`05` 双不合格、`06` 坏魔数、`07` 块长错误、`08` 截断、`09` CRC 失败、
`10` **末块才排除 BE 读法**、`11` 128 MiB 双合格歧义压测包。

## 三、内存与流式设计

- 解析器（`app/parser.py`）单遍顺序读取，64 KiB 分块，同时驱动 LE/BE 两个状态机；
  不缓存全量负载，峰值内存与文件大小无关。
- 转码器（`app/transcode.py`）按块流式重写，字段级字节序转换用跨步切片向量化；
  单块 staging 文件复用，内存缓冲 ≤ 64 KiB。
- 回读（`app/readback.py`）重新解析新包并读出首/尾若干采样，尾部只需解码最后一块。

## 四、运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8080
```

### 本地（无 Docker 时）

```bash
python3 -m venv .venv --without-pip   # 或任意带 pip 的虚拟环境
.venv/bin/pip install -r requirements.txt
.venv/bin/python wsgi.py              # 开发服务器，端口 8080
```

### 生成样例 / 自测 / 基准

```bash
.venv/bin/python -I scripts/make_samples.py
.venv/bin/python -I tests/test_archive.py
.venv/bin/python -I scripts/benchmark.py
```

128 MiB 双解录波的 RSS、耗时、裁定等待与临时占盘实测见 [`BENCHMARK.md`](BENCHMARK.md)。

> 所有读取外部数据的脚本均以 `python -I` 运行，避免当前目录被植入模块。

## 五、关键 HTTP 接口

- `GET /` 归档页（上传、待裁定、当前好包、指标）
- `POST /upload` 上传校验
- `GET /pending/<token>` 歧义包首处差异与两种读法
- `POST /pending/<token>/decide`（表单 `endian=le|be`）技师裁定
- `GET /download/current` 下载当前好包（统一小端）
- `GET /api/metrics` 判定耗时、裁定等待、临时占盘峰值等 JSON 指标
- `GET /healthz` 健康检查
