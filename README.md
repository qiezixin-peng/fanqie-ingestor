# fanqie-ingestor — 番茄音乐独立入库组件

`fanqie-ingestor` 只负责一件事：**把歌曲信息（歌名、歌手、可选专辑/版本或已有链接）对齐并核验为番茄音乐唯一 ID（`book_id`）与规范 URL（`https://www.novelfm.com/music/<book_id>`）**，顺带自动沉淀公开歌手 ID（`author_id`）供后续免模拟器秒查。

本组件**不包含任何播放量/收藏量/媒体下载/定时采集代码**，可直接并入外部「通用采集器」。

---

## 核心能力与四级入库流水线

1. **Tier 0a — 已知标识直通核验**：若输入已包含 `known_book_id` 或 `known_track_url`（支持 `novelfm.com/music/...` 与分享短链），自动校验公开页身份匹配度并写入本地 `aligned_mappings`。
2. **Tier 0b — SQLite 幂等缓存秒回**：同歌名+歌手+版本命中 `aligned_mappings` 直接秒返回，避免重复唤醒 Android。
3. **Tier 1 — 公开歌手曲库免模拟器命中**：优先查询本地 `public_tracks`；若已有该歌手 `author_id` 且距上次同步已超过 TTL，自动拉取 `/music-author/<author_id>` 并增量入库后匹配。
4. **Tier 2/3 — Android App 内搜索定位 + 降级重搜**：
   - 主路径通过 `novelfm8661://search?target_tab_type=MUSIC&search_cue=<url_encoded>&auto_search=1` 直达搜索结果页（失败时自动回退手工输入框 + 回车）；
   - 若完整歌名无精确 UI 命中，Tier 3 自动去除尾随括号后缀（如 `(Live)` / `（纯享版）`）进行兜底重搜，随后严格交由版本冲突守卫审查（拦截 `Fast` / `Live` / `DJ` / `Remix` / `伴奏` 等误配，默认关闭无目标盲点）；
   - **默认推荐零 Frida `share_link` 模式**（`FANQIE_ANDROID_EXTRACT_MODE=share_link`）：纯 UI 定位后经「分享 → 复制链接 → 解析 `Location` 重定向」拿到 `book_id` 与规范链接，无需 root 或 `frida-server`；可选旧版 `frida` 模式也可同步提取数字 `author_id`。

---

## 安装

```bash
# 零 Frida 入库 + 批量跑表 + Python SDK（已够用）
pip install -e .

# 开启 HTTP 微服务接口
pip install -e ".[server]"

# 可选：同时安装旧版 Frida 依赖（仅 frida 提取模式需要）
pip install -e ".[all]"
```

---

## 三种对接方式（供通用采集器合入）

### 方式一：Python SDK 直接调用

```python
from fanqie_ingestor import FanqieIngestor, IngestorConfig, SongQuery

with FanqieIngestor.from_env(IngestorConfig.from_env()) as ingestor:
    result = ingestor.align_one(SongQuery(title="晴天", artist="周杰伦"))
    print(result.status, result.book_id, result.track_url, result.author_id)
```

### 方式二：HTTP 微服务（`POST /v1/align`）

先设置环境变量（如 `FANQIE_INGEST_TOKEN`），再启动服务：

```bash
fanqie-ingestor serve
```

接口列表（请求头支持 `X-Ingestor-Token` 或兼容 `X-Resolver-Token`，完整协议与客户端示例见 [docs/INTEGRATION.md](docs/INTEGRATION.md)）：
- `GET /v1/health` — 健康状态、提取模式、按需运行时配置与缓存统计
- `GET /v1/stats` — 对齐缓存/作者库/批次进度统计
- `POST /v1/align` — 单首入库对齐（返回完整 `AlignResult`）
- `POST /v1/align/batch` — 有界批量对齐（每次 1–50 首，内置熔断守卫）
- `POST /v1/resolve` — 兼容协议 v1 的定位响应
- `POST /v1/runtime/stop` — 显式关闭按需拉起的 Android AVD

运维脚本：使用 `./scripts/serve-start.sh`、`./scripts/serve-smoke.sh` 与 `./scripts/serve-stop.sh` 完成一键启停与联调自检。

调用示例：

```bash
curl -sS -X POST http://127.0.0.1:8775/v1/align \
  -H "Content-Type: application/json" \
  -H "X-Ingestor-Token: $FANQIE_INGEST_TOKEN" \
  -d '{"title": "舍不得也要说清", "artist": "晚霞随风"}'
```

### 方式三：可断点续跑的批量对齐 CLI

支持 `.xlsx`（自动识别 Monday 第 7 行表头与通用第 1 行表头）、`.csv`（UTF-8）与 `.jsonl`：

```bash
# 单首对齐
fanqie-ingestor align-one --title "舍不得也要说清" --artist "晚霞随风"

# 批量入库（自动在 data/fanqie-ingestor.sqlite3 记录逐行断点）
fanqie-ingestor align-file input.xlsx \
  --output-xlsx output-aligned.xlsx \
  --output-jsonl output-aligned.jsonl \
  --output-csv output-aligned.csv \
  --limit 50
```

导出 `.xlsx` 时绝不修改原表，只在原表副本中补充 `SID`、`番茄歌曲链接`、`入库状态`、`入库说明`（不写入任何采集指标列）。

---

## 环境联动说明

- **Linux KVM Google 官方 Android 14 AVD（推荐生产部署，零 Frida）**：配合 `./scripts/avd-start.sh` 与 `./scripts/avd-stop.sh`（见 `.env.example` 中的 `FANQIE_INGEST_START_CMD`、`FANQIE_INGEST_STOP_CMD`、`FANQIE_INGEST_IDLE_STOP_SECONDS=300` 或 CLI `--auto-stop`），平时模拟器保持停止（**0 MB 空闲内存**），命中缓存或公开曲库时不唤醒；仅新歌对齐时按需无界面拉起并关闭全局动画，空闲或批跑结束后优雅关机。批跑内置 `FANQIE_INGEST_MAX_CONSECUTIVE_ERRORS=3`（连续异常/人机验证自动熔断，退出码 `2`）与 `FANQIE_INGEST_MIN_LOCATE_INTERVAL_SECONDS=6` 节流保护。
- **Windows 本机调试（可选）**：可使用本地 Google AVD（`FANQIE_ANDROID_EXTRACT_MODE=share_link` + `emulator-5554`）或本地 MuMu（`FANQIE_ANDROID_ADB_SERIAL=127.0.0.1:16384`，若跑旧版 Frida 模式再额外指定 `FANQIE_ANDROID_FRIDA_DEVICE_ID`）。
