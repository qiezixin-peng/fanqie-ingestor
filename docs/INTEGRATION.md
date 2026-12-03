# 番茄音乐独立入库组件（fanqie-ingestor）HTTP 对接手册

`fanqie-ingestor` 作为独立 HTTP 微服务运行（默认监听 `127.0.0.1:8775`），专职为 `:8082`（`datacenter-kimi` + Tyrion `profilo-collect-worker`）入库 Pass2 提供**番茄身份对齐、已知 SID 公开页权威核验、本地对齐缓存与 AVD 按需生命周期管理**，**不包含任何媒体下载、播放量/收藏量或定时采集逻辑**。

---

## 1. 服务启停、systemd 与自检（Linux KVM + Google AVD）

### 方式 A：`systemd --user`（推荐生产常驻）
模板位于 [`deploy/fanqie-ingestor.service`](file:///home/tyrion/agents/zixin/fanqie-ingestor/deploy/fanqie-ingestor.service)（内置 `ADB_MDNS=0`、清空包含 `NO_PROXY`/`no_proxy` 在内的代理环境变量、`NoNewPrivileges=true`、`UMask=0077`、`MemoryHigh=5G`、`MemoryMax=6G`、`Restart=on-failure` 与 `ExecStopPost=avd-stop.sh`）：

```bash
mkdir -p ~/.config/systemd/user
cp deploy/fanqie-ingestor.service ~/.config/systemd/user/fanqie-ingestor.service
systemctl --user daemon-reload
systemctl --user enable --now fanqie-ingestor.service
systemctl --user status fanqie-ingestor.service
```

> **注意**：`systemd --user` 与 `./scripts/serve-start.sh` 二选一运行，勿同时拉起两个实例争抢 `8775` 与 `emulator-5554`。

### 方式 B：脚本启停与端到端冒烟
```bash
# 启动（首次自动从 .env.example 生成 .env，建议确保 FANQIE_INGEST_HTTP_TRUST_ENV=false）
./scripts/serve-start.sh

# 基础只读冒烟（403 鉴权、200 健康检查、缓存命中不唤醒 AVD）
./scripts/serve-smoke.sh

# 完整端到端自检（含错误令牌、/v1/stats、/v1/tracks/{book_id}、allow_android=false、/v1/resolve、/v1/align/batch 与 runtime/stop）
./scripts/serve-smoke.sh --live-miss "底线" "桃之幺幺" --full

# 优雅停止 HTTP 服务并同步关闭底层 AVD（0 空闲内存）
./scripts/serve-stop.sh
```

---

## 2. 鉴权、来源 IP 边界与 HTTP 安全加固

默认关闭 OpenAPI 文档端点（`/docs`、`/redoc`、`/openapi.json` 均返回 HTTP `404`）。全站所有 HTTP 响应固定附带 `Cache-Control: no-store`，请求体上限固定为 **1 MiB（`1,048,576` 字节，超限返回 HTTP `413` + `error_code="payload_too_large"`，同时覆盖 `Content-Length` 预检与流式/分块传输）**。所有 `/v1/*` 接口必须通过以下校验（否则返回 HTTP `403`）：
1. **全局来源 IP 白名单**（可选）：`FANQIE_INGEST_ALLOW_SOURCES`（逗号分隔 IP/CIDR，如 `127.0.0.1,::1`；在 ASGI 中间件对全站所有路径生效，留空时由 `127.0.0.1` 绑定监听隔离）；
2. **访问令牌**：主请求头 `X-Ingestor-Token: <FANQIE_INGEST_TOKEN>`（兼容 `X-Resolver-Token`）；
3. **代理隔离**：`FANQIE_INGEST_HTTP_TRUST_ENV` 默认 `false`，避免主机环境变量中的 `HTTP_PROXY`/`HTTPS_PROXY` 劫持 `novelfm.com` 公开页核验请求。

---

## 3. 轻路径 / 重路径拆锁与进程级熔断设计

- **轻路径（永不抢 `android_lock`、绝不唤醒 AVD、不受 Android 熔断阻断）**：
  - `GET /v1/health`、`GET /v1/stats`、`POST /v1/circuit/reset`
  - `GET /v1/tracks/{book_id}`（已知 SID 公开页权威核验）
  - `POST /v1/align` / `POST /v1/align/batch` 中：传入 `known_book_id` / `known_track_url`、命中 SQLite `aligned_mappings`、命中公开曲库，或 `allow_android=false` 的请求
- **重路径（独占 `android_lock`，超时默认 `FANQIE_INGEST_LOCK_TIMEOUT_SECONDS=5.0`）**：
  - 需启动/控制 AVD 的 Android 搜索请求、`POST /v1/runtime/start`、`POST /v1/runtime/stop`
  - 单曲接口或运行时启停抢锁超时立即返回 **HTTP `503`** + 响应头 **`Retry-After: 5`** + JSON：
    ```json
    {"status": "error", "error_code": "ingestor_busy", "retryable": true, "reason": "Android 定位器正忙，请稍后重试"}
    ```
- **进程级 Android 熔断器**：
  - 遇到 `search_verification_required` 立即打开，或连续 `FANQIE_INGEST_MAX_CONSECUTIVE_ERRORS`（默认 `3`）次 Android 定位异常打开（自动排除 `invalid_query`、`invalid_known_identifier`、`conflicting_known_ids`、`ingestor_busy`、`circuit_open`）；
  - 打开后，所有需触发 Android 的请求立即 fail-fast 返回 `error_code="circuit_open", retryable=false` 且**不唤醒 AVD**；已知 SID 与缓存命中照常放行；
  - `FANQIE_INGEST_CIRCUIT_COOLDOWN_SECONDS`（默认 `0` 表示需人工调 `POST /v1/circuit/reset` 复位；`>0` 时到期自动复位）。

---

## 4. HTTP 接口规范

### `GET /v1/health`
返回服务配置、按需生命周期开关与非阻塞瞬时状态（`runtime_state`: `"stopped" | "starting" | "running" | "stopping"`，AVD 冷启/停机期间毫秒级响应不阻塞）、锁占用、进程级熔断快照、未命中缓存条目数及 SQLite 统计：

```json
{
  "status": "ok",
  "version": "0.4.3",
  "locator_mode": "local_android",
  "extract_mode": "share_link",
  "verify_public_page": true,
  "on_demand_configured": true,
  "runtime_active": false,
  "runtime_state": "stopped",
  "idle_stop_seconds": 300.0,
  "stop_on_close": true,
  "busy": false,
  "circuit_open": false,
  "circuit_reason": null,
  "circuit_opened_at": null,
  "consecutive_errors": 0,
  "last_error_code": null,
  "last_locate_at": "2026-12-03T07:05:12+00:00",
  "miss_cache_size": 0,
  "stats": {
    "aligned_mappings": 193,
    "public_authors": 0,
    "public_tracks": 438,
    "batch_items": 201
  }
}
```

### `GET /v1/tracks/{book_id}`（只读权威 SID 核验，`:8082` `sid_verify` 主接口）
- 可选查询参数 `?fresh=true` 绕过 `PublicPageVerifier` 60s 内存缓存强制实时读取；
- `book_id` 非法（非 10–30 位纯数字）返回 HTTP `400`（`invalid_book_id`）；
- 公开页超时返回 HTTP `504`（`public_page_timeout`），其余网络/状态/解析错误返回 HTTP `502`（携带 `error_code` 与 `retryable`，绝不伪装成“不存在”）。

成功响应（HTTP `200`）：
```json
{
  "status": "ok",
  "book_id": "7709337678893812761",
  "track_url": "https://www.novelfm.com/music/7709337678893812761",
  "title": "底线",
  "artist": "桃之幺幺",
  "album": null,
  "version": null,
  "genre": null,
  "author_id": null,
  "response_sha256": "<64位hex>",
  "from_cache": false
}
```

### `POST /v1/align`（单曲入库与匹配）
请求体新增 `allow_android: bool = true`：
```json
{
  "request_id": "song-001",
  "title": "底线",
  "artist": "桃之幺幺",
  "album": null,
  "version": null,
  "known_book_id": null,
  "known_track_url": null,
  "use_cache": true,
  "allow_android": true
}
```
- 响应体新增 `retryable: bool` 与 `miss_reason: string | null`；
- 当 `allow_android=false` 且仅靠已知 ID / 本地缓存 / 公开曲库未命中时，直接返回 `status="not_found", miss_reason="android_disabled"`（不唤醒 AVD）；
- 完整走完定位流程后的 `not_found` / `needs_review` 会写入内存短 TTL 未命中缓存（默认 `FANQIE_INGEST_MISS_CACHE_TTL_SECONDS=600`，`use_cache=false` 可绕过，绝不缓存 `error`）。

### `POST /v1/align/batch`（有界批量入库，1–50 首）
请求体：`{"items": [<AlignRequestItem>, ...], "use_cache": true, "allow_android": true}`；支持按请求与条目合并控制 `use_cache` / `allow_android`。响应额外包含进程级 `circuit_open` 字段，便于调用方在混合批（含已知 SID 与搜索）部分放行时仍能准确感知熔断状态。

### `POST /v1/runtime/start` & `POST /v1/runtime/stop`
显式预热或关闭底层 AVD（走 `android_lock`，忙时返回 `503` + `Retry-After: 5`）。

### `POST /v1/circuit/reset`
人工重置进程级 Android 熔断状态与连错计数，返回 `{"status": "ok", "circuit_open": false, ...}`。

### `POST /v1/resolve`（兼容协议 v1）
接收 `{"protocol_version": 1, "song": {"song_id": "...", "title": "...", "artists": "..."}}`，抢锁超时同样返回 `503` + `ingestor_busy`。

---

## 5. `:8082` Pass2 四桶映射与错误处理建议

| 组件返回值 | `:8082` 推荐落桶 | 说明 |
|---|---|---|
| `status == "aligned"` 或 `GET /v1/tracks/{book_id}` `200` | **入库锁定 (`aligned`)** | 写入权威 `book_id`、`track_url`、`matched_title`/`matched_artist` 及 `response_sha256` |
| `status == "needs_review"` | **人工复核 (`needs_review`)** | 结合 `miss_reason`（如 `version_mismatch`、`ambiguous_candidates`）人工确认 |
| `status == "not_found"` | **未匹配 (`not_found`)** | 见下方 `miss_reason` 规范枚举区分空结果、唱版冲突、歌名/歌手偏差或 `android_disabled` |
| `status == "error"` 或 HTTP `503` | **异常重试 / 停机人工** | `retryable == true`（`503` `ingestor_busy`、`search_network_error`、`locator_adb_failed`）按退避重试；`retryable == false`（`circuit_open`、`search_verification_required`）停止盲目重戳，排除后调 `/v1/circuit/reset` |

规范 `miss_reason` 枚举：
- `empty_search`：曲库与搜索无候选
- `version_mismatch`：存在候选但版本词冲突
- `title_ok_singer_mismatch`：歌名匹配但歌手不符
- `singer_ok_title_mismatch`：歌手匹配但歌名不符
- `no_title_no_singer_match`：歌名与歌手均未达标
- `ambiguous_candidates`：多高分候选分差不足
- `android_disabled`：请求指定 `allow_android=false` 且离线 tier 未命中

> **联调数据库隔离建议**：`:8082` 联调跑测试表前，建议先执行 `mkdir -p data/8082-test && cp data/monday-prod/ingestor.sqlite3 data/8082-test/ingestor.sqlite3` 并调整 `FANQIE_INGEST_DB_PATH` 到测试库路径，避免测试脏数据写入周一生产缓存。
