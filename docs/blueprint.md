# Hybrid Legacy Agent — 設計藍圖

> 目標：把外部新系統的訂單同步到一套 10 年前的老 ERP。API 能用就走 API；API 缺功能、
> 維護中或逾時，就自動降級成 Playwright 操作老網頁後台。不論走哪條路、重試幾次、
> 中途當機幾次，**同一個 `external_order_id` 在 ERP 裡最多只能有一筆**。

本文件是實作的依據；程式碼裡的狀態轉換、錯誤分類都必須能對回這裡的表格。

---

## 1. 名詞

| 名詞 | 意思 |
|---|---|
| `idempotency_key` | 就是外部系統的 `external_order_id`。本地帳本與 ERP 端查重都用它。 |
| 本地帳本（ledger） | Agent 自己的 SQLite，記錄每把 key 的同步狀態（`PENDING` / `COMPLETED` / `FAILED`）。 |
| Pre-flight check | 每一次「準備送出」之前，先到 ERP 查這把 key 是否已存在。 |
| 模糊結果（ambiguous） | 已經送出，但沒收到明確回應（逾時、畫面卡死）。ERP 可能寫了、也可能沒寫。 |
| 路由（route） | `api`：用 REST API 建單；`browser`：用 Playwright 操作老後台建單；`skipped_idempotent`：本次沒有送出任何建單請求，因為確認訂單早已存在。 |

---

## 2. 本地帳本狀態機

### 2.1 狀態

- `(無紀錄)`：這把 key 從未被處理過。
- `PENDING`：某個 run 正持有租約（lease）處理中；或上一個 run 處理到一半當掉（租約過期）。
- `COMPLETED`：已確認 ERP 有這筆訂單（終態，永不離開）。
- `FAILED`：這次 run 放棄了（不可重試錯誤，或重試用盡）。下次 run 可以重新認領。

### 2.2 轉換（純文字條列）

1. `(無紀錄)` → `PENDING`：`acquire()` 成功，寫入 payload 雜湊、`lease_owner=run_id`、`lease_expires_at=now+lease`。
2. `FAILED` → `PENDING`：新的 run 用相同 payload 重新 `acquire()`。`attempts` 累加保留。
3. `PENDING`（租約已過期）→ `PENDING`（新擁有者）：前一個 run 當掉，新 run 接手。
   因為前一個 run 可能已經送出，接手後**一定先做 pre-flight**（所有路徑本來就會做）。
4. `PENDING` → `COMPLETED`：只有租約擁有者可以寫。觸發條件任一：
   - API 回 `201`；
   - 瀏覽器看到「訂單建立成功」橫幅並解析出 ERP 單號；
   - pre-flight 查到 ERP 已有此 key。
5. `PENDING` → `FAILED`：只有租約擁有者可以寫。觸發條件任一：
   - 不可重試錯誤（`400/422` 資料錯誤、`401/403` 設定錯誤、網頁顯示資料驗證錯誤）；
   - 重試次數用盡；
   - pre-flight 無法完成（查不到「有」或「沒有」時，禁止盲送）且重試用盡。
6. `COMPLETED` → 任何狀態：**禁止**。再次送入同一 key、同一 payload → 直接回報
   `skipped_idempotent`，不碰 ERP。
7. 任何狀態下收到「同 key、不同 payload」→ 不改帳本，該筆回報 `FAILED`
   （`IDEMPOTENCY_CONFLICT`），由人處理。
8. `PENDING`（租約未過期、擁有者是別的 run）→ 本 run 不處理，回報 `FAILED`
   （`IN_PROGRESS_ELSEWHERE`）。
9. `PENDING` → `FAILED`（`REMOTE_PAYLOAD_MISMATCH`）：pre-flight 在 ERP 找到這把 key，
   但客戶、料號、數量、單價、類型任一欄與本次 payload 不同（本地帳本遺失時，第 7 條擋不到）。
   不送出、不覆寫，交給人處理。
10. `PENDING` → `PENDING`（續租，`renew()`）：每次送出建單請求的前一刻，擁有者確認租約還在自己手上並延長。
    租約過期但沒人接手 → 續租成功；已被別的 run 接手 → 丟 `LedgerError`，這次 run 不送出（§3.3）。

`acquire()` 在單一 `BEGIN IMMEDIATE` 交易內完成「讀狀態 → 判斷 → 寫入」，
所以多個 Agent 行程同時跑也不會兩個都拿到同一把 key。

### 2.3 單筆訂單在一次 run 內的流程

```
acquire(key)
 ├─ ALREADY_COMPLETED ─────────────────────────────► 結果: skipped_idempotent
 ├─ CONFLICT / IN_PROGRESS_ELSEWHERE ─────────────► 結果: FAILED（不碰 ERP）
 └─ PROCEED
     loop attempt = 1..max_attempts
       route = api（API 允許 且 熔斷器未開）否則 browser
       [api]     GET 查重 ─ 存在 ─► COMPLETED
                 確認並延長租約 ─ 已被接手／帳本無法存取 ─► FAILED（不送出，§3.3）
                 POST 建單 ─ 201 ─► COMPLETED(route=api)
                           ─ 400/422/401/403 ─► FAILED（fail-fast，不開瀏覽器）
                           ─ 501/503/逾時/連不上 ─► 本筆停用 API，立刻改 browser（不等 backoff）
       要走 browser 但網頁熔斷器開啟中 ─► CIRCUIT_OPEN（不開瀏覽器、不重試，帳本記 FAILED 供下次重跑）
       [browser] 登入 → 列表查重 ─ 存在 ─► COMPLETED
                 開新增頁 → 關公告 Modal → 填表 → 確認並延長租約 → 按一次「提交訂單」→ 等成功橫幅
                           ─ 成功 ─► COMPLETED(route=browser)
                           ─ 網頁驗證錯誤 ─► FAILED（不可重試）
                           ─ 逾時/例外 ─► 截圖+DOM 存證，指數退避後重試（下一輪會先 pre-flight）
     重試用盡 ─► FAILED
 訂單結束時，若這筆用過瀏覽器：依「最後一次瀏覽器嘗試」更新網頁熔斷器（§3.1）
```

### 2.4 結果欄位語意

- `route_used`：本次 run 最後一個**實際送出建單請求**的路由（`api` / `browser`）；
  若本次 run 從頭到尾都沒有送出建單請求（帳本或 pre-flight 一開始就發現已存在），則為
  `skipped_idempotent`；若在送出前就失敗（例如帳本衝突），則為 `none`。
- `status`：`COMPLETED` / `FAILED` / `CIRCUIT_OPEN`。`CIRCUIT_OPEN` = 這筆需要瀏覽器，但網頁熔斷器
  開啟中，所以根本沒有嘗試；`route_used` 為 `none`，除非先前的 API 請求可能已寫入（幽靈寫入），
  那就是 `api`，下一次 run 會先 pre-flight。
- `erp_order_no` 有值但 `status=FAILED`：ERP **已經有**這筆訂單，是別的環節出錯
  （`ledger_not_closed`：帳本未能結案；`remote_payload_mismatch`：內容不同）。不可當成沒送出。
- `duplicate_blocked`：Agent 原本要送出、但因帳本或 pre-flight 發現已存在而沒送出時為
  `true`。例如：畫面卡死後的重試，pre-flight 發現上一輪其實已寫入 → `route_used=browser`、
  `duplicate_blocked=true`。執行摘要的「擋下的重複下單次數」就是這個欄位為真的筆數。

---

## 3. Fallback 決策表

| 訊號（來源） | 分類 | 動作 | 會不會開瀏覽器 | 有沒有可能已寫入 |
|---|---|---|---|---|
| `2xx`（API POST） | 成功 | `COMPLETED`，route=`api` | 否 | 已寫入 |
| `400` / `422`（API） | 資料錯誤 | `FAILED`，fail-fast | **否** | 否 |
| `401` / `403`（API） | 設定錯誤（金鑰） | `FAILED`，fail-fast，需人處理 | **否** | 否 |
| `404`（API POST 路徑不存在）/ `405` / `501` | API 不支援 | 本筆停用 API，立刻降級 | 是 | 否 |
| `409`（API） | 已存在 | 以 GET 確認後 `COMPLETED` | 否 | 已存在 |
| `429`（API） | 限流 | 降級（不在 API 上空等） | 是 | 否 |
| `500` / `502` / `503` / `504`（API） | 服務不可用 | 降級；計入熔斷器 | 是 | 可能（視為模糊） |
| 連線失敗（API） | 服務不可用 | 降級；計入熔斷器 | 是 | 否 |
| 連上之後斷線（API POST 的 `ReadError`、`WriteError`、`RemoteProtocolError`） | **模糊結果** | 降級；計入熔斷器；瀏覽器送出前必做 pre-flight | 是 | **可能** |
| `200` / `201` 但沒有 ERP 單號（API POST 收到維護頁、代理頁；`api_invalid_body`） | **模糊結果** | 降級；計入熔斷器；瀏覽器送出前必做 pre-flight | 是 | **可能** |
| `200` 但不是可用的 JSON（API GET 查重；`api_get_invalid_body`） | 查重結果不可信 | 降級，由瀏覽器列表做 pre-flight；計入熔斷器 | 是 | — |
| 讀取逾時（API POST） | **模糊結果** | 降級；計入熔斷器；瀏覽器送出前必做 pre-flight | 是 | **可能** |
| API GET 查重失敗（任何原因） | 查重改走網頁 | 降級，由瀏覽器列表做 pre-flight | 是 | — |
| API GET 回傳的 `external_id` 與查詢的不同（`api_get_id_mismatch`） | 查重結果不可信 | 降級，由瀏覽器列表做完全比對；外部單號一律整段 URL 編碼 | 是 | — |
| 熔斷器開啟中 | API 近期連續故障 | 直接走瀏覽器，不再打 API | 是 | — |
| 網頁顯示「錯誤：…」驗證訊息 | 資料錯誤 | `FAILED`，不重試，留截圖 | 已開 | 否 |
| 網頁等待成功橫幅逾時（假卡死） | **模糊結果** | 截圖存證 → 退避 → 重試，重試前 pre-flight | 已開 | **可能** |
| 網頁元素找不到 / 頁面錯誤 / 其他例外 | 暫時性 | 截圖存證 → 退避 → 重試；若是**結構性**失敗（§3.1）計入網頁熔斷器 | 已開 | 視步驟而定 |
| 網頁熔斷器開啟中（連續 N 筆訂單的網頁路線以結構性失敗收場） | 老系統 UI 改版 | `CIRCUIT_OPEN`：不開瀏覽器、不重試；API 能處理的訂單不受影響 | 否 | 否（除非先前 API 幽靈寫入） |
| pre-flight 本身失敗 | 無法確認 | **禁止送出**；退避後重試 | — | — |
| pre-flight 找到、但內容與 payload 不同 | 同 key 不同內容 | `FAILED`（`remote_payload_mismatch`），不送出 | — | 已存在（別的內容） |
| 填完表單讀回的值與 payload 不同（`maxlength` 截斷） | 資料會被改壞 | `FAILED`（`form_value_mismatch`），不送出 | 已開 | 否 |

### 3.1 熔斷器（Circuit Breaker）

- 只有「服務不可用」類（`5xx`、連線失敗、逾時、`429`）計入；`501`（某類訂單 API 不支援）不計入，
  因為那是這筆訂單的特性，不代表 API 壞了。
- 連續 `breaker_threshold`（預設 3）次 → 開啟，`breaker_cooldown_s`（預設 30 秒）內所有訂單直接走瀏覽器。
- 冷卻後半開：放一筆試打 API，成功就關閉，失敗就再開一輪。

**網頁熔斷器**（`browser_breaker_threshold` 預設 3、`browser_breaker_cooldown_s` 預設 60 秒）：

- 計的是「筆」不是「次」：一筆訂單結束時，看它**最後一次瀏覽器嘗試**——
  - **結構性失敗** → 記一次失敗。結構性 = 送出前的步驟（查重列表、開新增頁、填表、按送出）
    發生 Playwright 逾時或錯誤，而且那一步有完整的步驟時間（不是被這次嘗試剩餘的 deadline 截短）；
    以及「按了送出但頁面完全沒反應」（`submit_not_registered`）。
  - **頁面正常** → 歸零（關閉）。頁面正常 = 成功、pre-flight 找到、或點擊已生效後才出事
    （假卡死、後台壞掉、網頁驗證錯誤），以及讀回值被截斷（`form_value_mismatch`）。
  - **無從判斷**（瀏覽器啟動失敗、deadline 用完、程式錯誤）→ 不計。
- 同一筆內的重試照常進行（選擇器逾時可能只是一時慢），只算一次。
- 開啟後：需要瀏覽器的訂單直接 `CIRCUIT_OPEN`；走 API 成功的訂單照常。
- 冷卻後半開：放**一整筆**訂單（含它的重試）當試驗，頁面正常就關閉，結構性失敗就再開。

### 3.2 重試與逾時

- 指數退避：第 n 次重試前等 `min(cap, base × 2^(n-1)) × jitter`，`jitter ∈ [0.5, 1.0]`
  （預設 `base=0.5s`、`cap=8s`）。
- 降級切換（API → 瀏覽器）不等待，直接換路。
- 每次嘗試都有硬性期限（deadline）：API 用 httpx 的 timeout；瀏覽器的每一步 timeout
  = `min(該步上限, deadline 剩餘時間)`，剩餘時間歸零立刻丟 `OperationTimeout`。
  所以單次嘗試的總時間有上限，不會因為某一步一直等而拖垮整批。

### 3.3 本地帳本出錯

帳本出錯只影響那一筆，後面的訂單照常處理，`run_finished` 一定會寫。每次都留一行 `event="ledger_error"`。

| 時機 | `error_code` | 結果 |
|---|---|---|
| 送出前發現租約已被別的 run 接手 | `ledger_lease_lost` | `FAILED`，不送出 |
| 送出前帳本無法存取（例如 `database is locked`） | `ledger_unavailable` | `FAILED`，不送出 |
| ERP 已有訂單，但寫 `COMPLETED` 時失敗 | `ledger_not_closed` | `FAILED`，保留 `erp_order_no` 與 `route_used` |
| 訂單本來就失敗，寫 `FAILED` 時又失敗 | 維持原本的錯誤碼 | `error` 後面加註帳本未能記錄 |

- 前兩種若同一次 run 先前送出的建單請求可能已寫入，`route_used` 仍是那條路由，訊息會寫明「可能已送達 ERP」。
- 帳本停在 `PENDING` 的訂單，等租約過期後由下一次 run 接手，一樣先 pre-flight，所以不會重複建單。
- 送出前延長的租約 = `max(lease_s, 這次嘗試剩餘的 deadline + 5 秒)`。deadline 之後不會再送出任何東西，
  所以從確認租約到最後一刻可能的點擊，別的 run 都接不走這筆。
- 擋不到的情況：行程在「確認租約」與「送出」之間被整個凍結（例如電腦休眠）超過租約時間。ERP 不認得租約，
  無法替我們拒絕遲到的請求。

---

## 4. Mock ERP 的混沌設計

| 混沌 | 觸發方式 | 目的 |
|---|---|---|
| 批發單（`order_type=wholesale`） | 永遠：API v1 回 `501` | 模擬「API 缺功能，只能人工從後台 key」 |
| API POST `501` / `503` / `timeout` / `timeout_commit` | 全域 `api_post_mode`、或依 `external_id` 的 glob 規則、或 `X-Chaos-Api` header | 強制觸發降級 |
| `timeout_commit` | 同上 | **先寫入再卡住不回應**：驗證 API 逾時後降級時，瀏覽器 pre-flight 擋下重複 |
| API GET `503` | 全域 `api_get_mode` 或規則 | 驗證查重改走網頁列表 |
| 公告 Modal | 機率 `modal_rate` 或 header | 隨機在載入後 0~1.2 秒跳出（`modal_after_min_ms`~`modal_after_max_ms`），蓋住「提交訂單」按鈕 |
| 人為延遲 | 機率 `delay_rate`，延遲 `delay_min_s`~`delay_max_s`（預設 1~3 秒） | 測等待策略與硬性逾時 |
| 假卡死 | 機率 `freeze_rate`、或規則、或 header | **後端先寫入成功**，回應卡 `freeze_seconds` 秒，前端轉圈不停 |
| 後台壞掉 | 規則 `web_submit: broken` | 新增頁沒有表單，用來「故意製造失敗」驗證截圖存證 |
| UI 改版 | `ui_revision: "2025"`（`ERP_UI_REVISION` 或管理端點） | 列表與新增頁的元素 ID 全部改名（`gvOrders`→`tblOrderList`、`frmOrder`→`orderEntryForm`、`btnSubmit`→`btnSaveOrder`…），真人照樣能用；驗證網頁熔斷器 |

控制方式（優先序由高到低）：
1. 每個請求的 header：`X-Chaos: modal=1,delay=0,freeze=1`、`X-Chaos-Api: 503`。
2. 執行中用管理端點更新：`PUT /__admin/chaos`。
3. 啟動時的環境變數：`ERP_CHAOS=1`（開啟預設機率）、`ERP_CHAOS_MODAL_RATE`、
   `ERP_CHAOS_DELAY_RATE`、`ERP_CHAOS_FREEZE_RATE`、`ERP_CHAOS_SEED`、`ERP_API_POST_MODE`、
   `ERP_API_GET_MODE`、`ERP_CHAOS_RULES`（JSON）、`ERP_UI_REVISION`。

隨機性全部來自 `seed` 固定的 RNG，同一個 seed、同一串請求會得到同樣的混沌，方便重現。

> **刻意的設計**：ERP 的 `orders.external_id` **沒有** UNIQUE 限制，API 與網頁也**不會**幫忙查重
> ——這正是 10 年前老系統的真實樣貌。所以 E2E 測得到的「零重複」完全歸功於 Agent 的防護，
> 不是資料庫擋下來的。

---

## 5. SQLite Schema

### 5.1 Mock ERP（`mock_erp`，預設 `.state/erp.db`）

```sql
CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,  -- ERP 單號 = 'SO-' || printf('%06d', id)
    external_id      TEXT    NOT NULL,                   -- 外部單號；刻意不加 UNIQUE
    customer_code    TEXT    NOT NULL,
    sku              TEXT    NOT NULL,
    quantity         INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL,
    order_type       TEXT    NOT NULL,                   -- 'retail' | 'wholesale'
    created_via      TEXT    NOT NULL,                   -- 'api' | 'web'
    created_at       TEXT    NOT NULL                    -- ISO-8601 UTC
);
CREATE INDEX IF NOT EXISTS idx_orders_external_id ON orders(external_id);

CREATE TABLE IF NOT EXISTS legacy_sessions (
    token       TEXT PRIMARY KEY,
    username    TEXT NOT NULL,
    created_at  REAL NOT NULL,                           -- epoch 秒
    expires_at  REAL NOT NULL
);
```

### 5.2 Agent 本地帳本（`agent`，預設 `.state/agent_ledger.db`）

```sql
CREATE TABLE IF NOT EXISTS sync_ledger (
    idempotency_key   TEXT PRIMARY KEY,                  -- = external_order_id
    payload_hash      TEXT NOT NULL,                     -- 正規化 payload 的 SHA-256
    status            TEXT NOT NULL CHECK (status IN ('PENDING','COMPLETED','FAILED')),
    route_used        TEXT,                              -- 'api' | 'browser' | 'skipped_idempotent'
    erp_order_no      TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,        -- 跨 run 累計的嘗試次數
    last_error        TEXT,
    lease_owner       TEXT,                              -- 持有租約的 run_id
    lease_expires_at  REAL,                              -- epoch 秒
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_events (                 -- 稽核：每一次狀態轉換
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key  TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    from_status      TEXT,
    to_status        TEXT NOT NULL,
    detail           TEXT,
    at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_key ON sync_events(idempotency_key);
```

兩個資料庫都開 `PRAGMA journal_mode=WAL` 與 `busy_timeout`，讀寫可並行。

---

## 6. 可觀測性

- 結構化 JSON Log：一行一個 JSON，寫到 `artifacts/logs/{run_id}.jsonl`。
  每筆訂單結束時一定有一行 `event="order_result"`，欄位至少包含：
  `run_id`, `order_id`, `route_used`, `attempts`, `latency_ms`, `status`, `artifact_path`，
  另附 `fallback_reason`、`duplicate_blocked`、`erp_order_no`、`error`。
  過程事件：`attempt_start`、`fallback`、`preflight_hit`、`backoff`、`artifact_captured`、`circuit_open`、`ledger_error`。
  網頁熔斷器：`attempt_failed.structural`、`browser_structural_failure`（含 `consecutive`/`threshold`）、
  `browser_circuit_open`（含 `reopened`）、`browser_circuit_half_open`、`browser_circuit_closed`、
  `browser_structural_streak_reset`、`browser_short_circuited`；`run_finished.summary.browser_breaker`
  記最後狀態、開啟次數、被快速中斷的筆數。
- 失敗存證：瀏覽器任何例外或逾時 → `artifacts/failures/{run_id}_{order_id}_{timestamp}.png` 與 `.html`。
  截圖本身也有 timeout（頁面可能卡死），截圖失敗不影響 DOM 存檔，也不會蓋掉原本的錯誤。

---

## 7. 不變式（測試必須守住）

1. ERP `orders` 表中，任何 `external_id` 的筆數 ≤ 1。
2. 收到 `400/422` 的訂單，不會啟動瀏覽器，也不會重試。
3. 送出建單請求之前，一定剛完成一次成功的 pre-flight（查得到「沒有」）。查不到結果就不送。
4. `COMPLETED` 是終態。
5. 每一次瀏覽器例外都會留下 `.png` + `.html`（截圖失敗時至少留 `.html`）。
6. `CIRCUIT_OPEN` 的訂單不會啟動瀏覽器、不會送出任何建單請求，帳本記 `FAILED`（下次 run 會重跑）。
7. 送出建單請求之前，一定剛確認過租約還在自己手上。失去租約或帳本無法存取時不送。
8. 帳本出錯只讓那一筆 `FAILED`，不會中止整批；ERP 已有的訂單一定保留 ERP 單號。
