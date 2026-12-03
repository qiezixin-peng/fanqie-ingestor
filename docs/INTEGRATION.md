# 番茄音乐独立入库组件（fanqie-ingestor）HTTP 对接手册

`fanqie-ingestor` 作为独立 HTTP 微服务运行，专职完成「`title + artist`（或已知链接）→ 已核验 `book_id` + 规范 URL `https://www.novelfm.com/music/<book_id>`」的入库对齐，**不包含任何媒体下载、播放量/收藏量或定时采集逻辑**。

---

## 1. 服务启停与自检（Linux KVM + Google AVD）

所有脚本均采用**按需拉起、空闲自动关机**策略，默认监听 `127.0.0.1:8775`：

```bash
# 首次运行自动从 .env.example 生成 .env 与随机 X-Ingestor-Token（权限 600）
./scripts/serve-start.sh

# 冒烟自检（先验证 403 鉴权、200 健康检查、缓存命中不唤醒 AVD）
./scripts/serve-smoke.sh

# 可选：端到端验证未命中缓存时按需拉起 AVD，并通过 POST /v1/runtime/stop 关闭 AVD
./scripts/serve-smoke.sh --live-miss "底线" "桃之幺幺"

# 完整端到端自检（额外覆盖错误令牌、/v1/stats、/v1/resolve、/v1/align/batch 与熔断未触发）
./scripts/serve-smoke.sh --live-miss "底线" "桃之幺幺" --full

# 优雅停止 HTTP 服务并确保底层 AVD 同步关机（0 MB 空闲内存）
./scripts/serve-stop.sh
```

---

## 2. 鉴权规则

除文档外，所有 `/v1/*` 接口必须携带访问令牌（否则返回 `403`）：
- 主请求头：`X-Ingestor-Token: <FANQIE_INGEST_TOKEN>`
- 兼容请求头：`X-Resolver-Token: <FANQIE_INGEST_TOKEN>`

---

## 3. HTTP 接口规范

### `GET /v1/health`
检查服务状态、工作模式、按需生命周期开关与当前 SQLite 统计：

```json
{
  "status": "ok",
  "version": "0.3.4",
  "locator_mode": "local_android",
  "extract_mode": "share_link",
  "verify_public_page": true,
  "on_demand_configured": true,
  "runtime_active": false,
  "idle_stop_seconds": 300.0,
  "stop_on_close": true,
  "stats": {
    "aligned_mappings": 100,
    "public_authors": 0,
    "public_tracks": 120,
    "batch_items": 110
  }
}
```

### `GET /v1/stats`
返回当前已落盘对齐映射数、公开曲库数及批跑条目统计。

### `POST /v1/align`（单曲入库，推荐主接口）
请求体：
```json
{
  "request_id": "song-001",
  "title": "底线",
  "artist": "桃之幺幺",
  "album": null,
  "version": null,
  "known_book_id": null,
  "known_track_url": null,
  "use_cache": true
}
```

成功响应示例（`200`）：
```json
{
  "request_id": "song-001",
  "query_title": "底线",
  "query_artist": "桃之幺幺",
  "status": "aligned",
  "book_id": "7709337678893812761",
  "track_url": "https://www.novelfm.com/music/7709337678893812761",
  "author_id": null,
  "matched_title": "底线",
  "matched_artist": "桃之幺幺",
  "matched_album": null,
  "matched_version": null,
  "confidence": 0.9,
  "title_score": 1.0,
  "artist_score": 1.0,
  "match_source": "android_share_link",
  "reason": "App 定位并经公开页核验一致",
  "reasons": [],
  "error_code": null,
  "candidates": []
}
```

### `POST /v1/align/batch`（有界批量入库，1–50 首）
请求体：`{"items": [<AlignRequestItem>, ...], "use_cache": true}`

内置与 CLI 一致的熔断守卫：
- 遇到 `search_verification_required` 立即中断循环并返回 `aborted: true`；
- 连续 `FANQIE_INGEST_MAX_CONSECUTIVE_ERRORS`（默认 `3`）次 `status == "error"` 时自动熔断停跑；
- 响应包含 `total`、`processed`、`aligned`、`needs_review`、`not_found`、`error`、`aborted`、`abort_reason`、`results`。

### `POST /v1/resolve`（兼容协议 v1）
供旧版协议调用方无缝接入：接收 `{"protocol_version": 1, "song": {"song_id": "...", "title": "...", "artists": "..."}}`，返回 `book_id`、`track_url`、`author_id` 与 `candidates`。

### `POST /v1/runtime/stop`
外部采集器在完成一轮入库提交后，可显式调用该接口立即关闭按需拉起的 AVD，无需等待 `FANQIE_INGEST_IDLE_STOP_SECONDS` 空闲计时：

```json
{
  "status": "ok",
  "on_demand_configured": true,
  "runtime_active": false
}
```

---

## 4. `status` 与关键 `error_code` 处理建议

| `status` | 含义 | 调用方处理建议 |
|---|---|---|
| `aligned` | 已锁定并经公开页核验 | 可直接写入 `book_id` 与 `track_url` |
| `needs_review` | 有候选但存在版本/歌名/歌手偏差 | 标为待人工复核，勿自动采信 |
| `not_found` | 公开库与 App 搜索均未匹配 | 记录未找到，通常无需重试 |
| `error` | 临时故障、网络异常或风控触发 | 查看 `error_code` 决定是否重试或暂停 |

常见 `error_code`：
- `search_verification_required`：**立即停止批量请求**，检查人机验证状态；
- `search_network_error` / `locator_adb_failed` / `share_link_extract_failed` / `share_link_resolve_failed`：瞬态或设备通信异常，按熔断策略暂停后重试；
- `runtime_start_failed` / `runtime_stop_failed`：底层 AVD 启动或停机脚本执行失败。

---

## 5. 调用示例

### `curl` 示例
```bash
curl -sS -X POST http://127.0.0.1:8775/v1/align \
  -H "Content-Type: application/json" \
  -H "X-Ingestor-Token: $FANQIE_INGEST_TOKEN" \
  -d '{"request_id":"req-1","title":"底线","artist":"桃之幺幺"}'
```

### Python `httpx` 客户端示例
```python
import httpx

with httpx.Client(
    base_url="http://127.0.0.1:8775",
    headers={"X-Ingestor-Token": "your-secret-token"},
    timeout=180.0,
) as client:
    res = client.post("/v1/align", json={"title": "底线", "artist": "桃之幺幺"})
    res.raise_for_status()
    data = res.json()
    if data["status"] == "aligned":
        print(data["book_id"], data["track_url"])
    # 一批处理完也可显式释放 AVD
    client.post("/v1/runtime/stop")
```
