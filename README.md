# Hybrid Legacy Agent

**用 API 同步訂單到 10 年前的老 ERP；API 不行就自動改用 Playwright 操作老後台。不論重試幾次、中途當機幾次，都不會重複下單。**

模擬的是 Forward Deployed Engineer 常見的現場：新系統的訂單要進一套 2014 年的 ERP。這套 ERP 的 API 只做了一半（批發單不支援）、會維護停機、會逾時；網頁後台會跳公告擋住按鈕、會隨機變慢，甚至「送出後畫面卡死，但後端其實已經寫進去了」。而且它的資料庫**沒有**唯一鍵，送兩次就是兩張單。

所有決策都是確定性程式碼：沒有 LLM、沒有 Redis/Celery，本機用 Python + SQLite + Chromium 就能跑。

![Agent 在 Chaos Mode 下操作老後台：登入、填單、等處理中、送出成功；下一筆先用列表查重，被公告 Modal 擋住後自動關閉，再填單送出](docs/demo.gif)

<sub>`python cli.py demo --headed --slow-mo 400 --browser-channel chrome --record-video <資料夾>` 實錄（16 秒片段）：W01 批發單（API 回 501 → 改走網頁）送出成功；U01（API 503）先在列表「完全符合」查重，接著被【系統公告】擋住、自動按「我知道了」，再填單送出。</sub>

---

## 架構

```
                      ┌──────────────────────── HybridSyncAgent（orchestrator.py）────────────────────────┐
 新系統訂單 ──► 驗型別 ─┤ ① 本地帳本 acquire(key)   SQLite：PENDING / COMPLETED / FAILED + 租約               │
                      │      ├─ 已 COMPLETED ─────────────────────────────► skipped_idempotent（不碰 ERP） │
                      │      └─ PROCEED                                                                  │
                      │ ② 選路：API 允許 且 熔斷器關閉？                                                   │
                      │      ├─ 是 ─► APIClient：GET 查重 ─► POST 建單                                    │
                      │      │          201 ─► COMPLETED(api)                                           │
                      │      │          400/422/401 ─► FAILED（fail-fast，不開瀏覽器）                   │
                      │      │          501/503/逾時/連不上 ─► 立刻降級 ─┐                               │
                      │      └─ 否 ──────────────────────────────────────┤                               │
                      │                                                  ▼                               │
                      │          網頁熔斷器開啟中？ 是 ─► CIRCUIT_OPEN（不開瀏覽器、不重試、API 單照常） │
                      │          PlaywrightWorker：登入 ─► 列表查重（pre-flight）─► 開表單                │
                      │          ─► 關公告 Modal（locator handler）─► 填表＋逐欄讀回比對                   │
                      │          ─► 按一次「提交訂單」並確認點擊生效 ─► 等成功橫幅                          │
                      │              逾時/例外 ─► 截圖＋DOM 存證 ─► 指數退避 ─► 重試（先 pre-flight）      │
                      │ ③ 結果寫回帳本 ＋ 一行 JSON log（run_id, order_id, route_used, attempts, ...）    │
                      └──────────────────────────────────────────────────────────────────────────────────┘
                                       │ REST /api/v1                    │ HTML /legacy（session cookie）
                                       ▼                                 ▼
                      ┌──────────────── Mock Legacy ERP（FastAPI + SQLite）────────────────┐
                      │ orders（external_id 刻意不唯一）  Chaos：501/503/逾時/幽靈寫入、        │
                      │                                    公告 Modal、1~3 秒延遲、假卡死、後台壞掉 │
                      │                                    UI 改版（元素 ID 全部改名）              │
                      └────────────────────────────────────────────────────────────────────┘
```

完整的狀態機、Fallback 決策表、SQLite schema 在 [docs/blueprint.md](docs/blueprint.md)。

## 一鍵啟動

```powershell
pip install -r requirements.txt
python -m playwright install chromium
python cli.py demo
```

`demo` 會自動在 `8000` 埠啟動 Mock ERP（已經有在跑就直接連上；8000 被別的程式占用就加 `--port 8010`），開 Chaos Mode 送出 21 筆混合訂單，最後印出執行摘要表，並逐筆比對是否符合預期。要證明重播安全，照摘要最後一行的指令重跑同一批（`--batch-id`），結果會是全部 `skipped_idempotent`、ERP 一筆都沒多。

親眼看瀏覽器操作：

```powershell
python cli.py demo --headed --slow-mo 400 --browser-channel chrome
```

`--slow-mo 400` 讓每個瀏覽器動作之間停 400 ms；`--record-video <資料夾>` 會把整段操作錄成 `.webm`。`--browser-channel chrome`（或 `msedge`）改用電腦上已安裝的瀏覽器：在開發機上，Playwright 附帶的 Chromium 有畫面版本啟動失敗（Windows 錯誤 14001），無畫面版本正常；遇到時錯誤訊息會直接提示改用這個參數。

其他指令：

```powershell
python cli.py serve --chaos          # 只啟動 Mock ERP（http://127.0.0.1:8000/legacy，帳號 clerk01 / legacy-pass-2014）
python cli.py sync my_orders.json    # 同步自己的訂單（JSON 陣列）；同樣支援 --headed / --slow-mo / --browser-channel
python -m pytest                     # 單元 + 整合 + E2E 全部測試
```

| 環境變數 | 用途 |
|---|---|
| `HLA_ERP_URL` / `HLA_LEDGER_PATH` / `HLA_MAX_ATTEMPTS` | ERP 位址、本地帳本位置、每筆最多嘗試次數 |
| `HLA_HEADLESS=0` / `HLA_SLOW_MO_MS` / `HLA_BROWSER_CHANNEL` / `HLA_RECORD_VIDEO_DIR` | 與 `--headed` / `--slow-mo` / `--browser-channel` / `--record-video` 相同 |
| `HLA_BROWSER_BREAKER_THRESHOLD` / `HLA_BROWSER_BREAKER_COOLDOWN_S` | 網頁熔斷器：連續幾筆結構性失敗就開啟（預設 3）、開啟多久後放一筆試驗（預設 60 秒） |

## 設計重點

### 1. 分層降級（Fallback）

| 訊號 | 動作 |
|---|---|
| `201` | 完成，route=`api` |
| `400` / `422` / `401` / `403` | **fail-fast**：直接 FAILED，不重試、不開瀏覽器 |
| `501`（例如批發單 API 不支援）/ `404` / `405` | 本筆立刻改走瀏覽器；**不**計入熔斷器 |
| `503` / `5xx` / `429` / 連線失敗 / 逾時 | 立刻改走瀏覽器；計入熔斷器（連續 3 次就開，30 秒內所有訂單直接走瀏覽器） |
| `200` 但內容是維護頁、代理頁 | 查重：改由瀏覽器列表查。建單：視為「可能已寫入」，先查重再決定 |
| API 查重失敗 | 查重改由瀏覽器列表做，**絕不**把「查不到」當成「不存在」 |
| 要走瀏覽器、但網頁熔斷器開啟中 | `CIRCUIT_OPEN`：不開瀏覽器、不重試，毫秒級結束；API 能處理的訂單不受影響（見下方第 5 點） |

### 2. 雙重冪等防護

- **本地帳本**（SQLite）：`idempotency_key = external_order_id`，狀態 `PENDING → COMPLETED / FAILED`。認領在同一個 `BEGIN IMMEDIATE` 交易裡完成，並附租約：多個 Agent 行程同時跑也只有一個拿得到同一張單；行程當掉後租約過期，下一個 run 接手。同一個 key 換了內容送進來，會被擋下（`idempotency_conflict`）。每次送出前一刻再確認並延長租約，已被別的行程接手就不送（`ledger_lease_lost`）。
- **帳本出錯不拖垮整批**：帳本被鎖住或租約遺失時，只有那一筆 FAILED，後面照常。ERP 已建立的訂單會保留 ERP 單號並標成 `ledger_not_closed`，不會被當成沒送出（規則見 [blueprint §3.3](docs/blueprint.md)）。
- **遠端 pre-flight**：每一次「準備送出」前（含每次重試）都先到 ERP 查。API 路線用 `GET /api/v1/orders/{id}`，瀏覽器路線用列表的「完全符合」查詢，並在程式裡再逐字比對，避免 `ORD-1` 誤中 `ORD-10`。查到了就不送；查的時候失敗就退避重試，不盲送。查到的訂單內容與這次 payload 不同時，回報 `remote_payload_mismatch` 交給人處理，不會再建一張。
- **模糊結果的處理**：API 寫入後才逾時（幽靈寫入），或網頁送出後卡死，都視為「可能已寫入」。下一步的 pre-flight 會發現它，結果標記 `duplicate_blocked=true`。

### 3. 瀏覽器容錯

- 公告 Modal：用 Playwright `add_locator_handler` 註冊，任何動作被擋住時自動關閉。
- 點擊確認：按下「提交訂單」後，檢查處理中遮罩是否出現，以此證明點擊真的生效。被 Modal 吃掉的點擊才重按，生效過的絕不重按。
- 防止老系統默默截斷：填完逐欄讀回比對（舊表單有 `maxlength`，`C00001` 會變成 `C0000`），不一致就 fail-fast。
- 硬性逾時：每次嘗試有 deadline，每一步的 timeout = `min(該步上限, 剩餘時間)`。
- 失敗存證：任何例外或逾時都存 `artifacts/failures/{run_id}_{order_id}_{timestamp}.png` 與 `.html`。HTML 開頭附 URL 與錯誤原因；截圖本身有 timeout，失敗也不會蓋掉原本的錯誤。

### 4. 可觀測性

每筆訂單一行 `order_result` JSON（`artifacts/logs/{run_id}.jsonl`）：

```json
{"event":"order_result","run_id":"...","order_id":"DEMO-F01","status":"COMPLETED","route_used":"browser",
 "attempts":3,"latency_ms":9120,"duplicate_blocked":true,"fallback_reason":"api_not_implemented",
 "erp_order_no":"SO-000009","artifact_path":"artifacts/failures/..._DEMO-F01_....png"}
```

過程事件：`attempt_start`、`fallback`、`preflight_hit`、`backoff`、`modal_dismissed`、`artifact_captured`、`circuit_open`、`remote_payload_mismatch`。

### 5. 網頁熔斷器（老系統 UI 改版時快速失敗）

老 ERP 換了一版畫面（元素 ID 全改），Agent 的選擇器全部找不到東西。沒有熔斷器時，每一筆網頁訂單都要把重試用完才失敗（預設每筆約 37 秒），整批一路慢慢錯下去。

- **只計「結構性失敗」**：送出前的步驟（查重列表、開新增頁、填表、按送出）發生選擇器逾時、元素找不到、頁面打不開，或按了送出頁面完全沒反應。**不計**：送出後等不到結果（假卡死、後台壞掉，那是後端不是畫面）、資料驗證錯誤、瀏覽器啟動失敗、這次嘗試的時間預算用完。所以 Chaos 跑再多次假卡死也不會誤開。
- **以「筆」為單位**：一筆訂單內的重試照常（選擇器逾時可能只是一時慢），結束時看最後一次瀏覽器嘗試；連續 3 筆（`HLA_BROWSER_BREAKER_THRESHOLD`）都以結構性失敗收場就 `OPEN`。中間有一筆網頁正常就歸零。
- **開啟之後**：需要瀏覽器的訂單直接回 `CIRCUIT_OPEN`（不開瀏覽器、不重試、不截圖，帳本記 `FAILED`，下次 run 會重跑）；走 API 的訂單照常完成。若這筆先前的 API 請求可能已寫入（幽靈寫入），`route_used=api` 並寫明，下次 run 一定先 pre-flight。
- **冷卻後半開**：60 秒（`HLA_BROWSER_BREAKER_COOLDOWN_S`）後放一整筆訂單當試驗，頁面正常就關閉，否則再開。
- **看得到**：JSON log 有 `browser_structural_failure`（第幾筆／門檻）、`browser_circuit_open`、`browser_short_circuited`、`browser_circuit_half_open`、`browser_circuit_closed`，`attempt_failed` 帶 `structural`；CLI 摘要多了「網頁熔斷器」狀態與「熔斷快速中斷 (CIRCUIT_OPEN)」筆數，明細的 status 欄直接顯示 `CIRCUIT_OPEN`。

## 實測穩定度（2026-12-18，本機 Windows 10 / Python 3.13 / Chromium headless）

E2E（[tests/e2e/test_chaos_e2e.py](tests/e2e/test_chaos_e2e.py)）讓 ERP 開著 Chaos Mode（公告 Modal 60%、1~3 秒延遲 40%、假卡死 20%），對同一台 ERP 連跑三輪，最後**直接打開 ERP 的 SQLite 檔**查重複：

| 輪次 | 內容 | 筆數 | 結果（seed 20261218） |
|---|---|---|---|
| run 1 | 混合批次：正常 / 501 / 503 / 幽靈寫入 / 假卡死 / 400 / 後台壞掉 / 重送 / 衝突 | 21 | API 8、Browser 9、冪等跳過 3；擋下重複 8；平均 3.5 s、p95 9.4 s；截圖 7 張 |
| run 2 | 同一批、同一本地帳本重送 | 20 | 18 筆冪等跳過，ERP **0** 筆新增 |
| run 3 | 刪掉本地帳本 **且** API 查詢全掛（503） | 16 | 熔斷器開啟，全靠瀏覽器列表 pre-flight：15 筆擋下、1 筆內容不符被攔，ERP **0** 筆新增 |
| 驗收 | ERP `orders` 表 | 15 列 | 重複 `external_id`：**0** |

run 1 的 3 筆失敗、run 2 和 run 3 各 2 筆失敗，都是刻意設計的情境：400 資料錯誤、後台壞掉、同 key 不同內容。測試會斷言它們「以正確的方式失敗」。

**多 seed 重複執行**（修掉 flaky 之後）：seed `1`、`42`、`777`、`20261218`（兩次）共 5 次 E2E，全數通過（11/11，每次 80~113 秒）。

| 5 次合計 | 數值 |
|---|---|
| 同步決策（訂單筆次） | 285 |
| ERP 重複訂單 | **0** |
| 觸發降級 | 130 |
| 公告 Modal 擋住並被自動關閉 | 31 |
| 模糊結果（幽靈寫入 / 假卡死）由 pre-flight 接住、未重送 | 25 |
| 失敗截圖 | 40 張 |
| 點擊沒生效 / 非預期例外 | 0 / 0 |

整套測試：`python -m pytest` → **181 passed**（unit 147、integration 18、e2e 16，約 150 秒）。瀏覽器整合測試在補回歸測試前另外連跑過 5 次，每次都是 11/11。

上面 E2E 的數字對應版本庫裡的 `artifacts/e2e_last_run.json`、`artifacts/e2e_breaker_last_run.json`。平常跑測試（含每次交付）只會把紀錄寫到 `artifacts/logs/`（不進版本庫），不會改到這兩個檔；要刻意更新時加上環境變數，並在同一個 commit 裡改 README 的數字：

```powershell
$env:HLA_UPDATE_RECORDS = "1"; python -m pytest tests/e2e; Remove-Item Env:HLA_UPDATE_RECORDS
```

### 外部公開數據壓測（DummyJSON，50 筆）

上游資料不是自己編的：取 [DummyJSON](https://dummyjson.com/carts) 公開購物車的前 40 個品項，每個品項當一張訂單；數量 ≥ 4 是批發單（API 不支援，必須走網頁）；價格維持上游給的 JSON 浮點數，其中 3 筆刻意帶「救得回來的髒資料」（數量是字串、客戶代碼前後有空白、價格是字串）。再加 5 筆原封不動的重送、5 筆壞資料：

| 壞資料 | 預期 |
|---|---|
| 商品名稱直接當料號（`Blue Frock`）、數量 0、價格三位小數 | ERP 回 400 → fail-fast |
| 客戶代碼缺漏 | Agent 收件時就擋下，完全不連 ERP |
| `DJ-001-01#R`：內容與已存在的 `DJ-001-01` 相同、單號多了 `#` | ERP 回 400；**絕不能被當成 `DJ-001-01` 已存在**（見除錯紀錄 3） |

```powershell
curl.exe -o carts.json "https://dummyjson.com/carts?limit=0"
python -I tools/dummyjson_batch.py carts.json samples/dummyjson_50.json   # 已附上產出的 samples/dummyjson_50.json
python cli.py serve --chaos
python cli.py sync samples/dummyjson_50.json                              # 另開一個終端機
```

實測（Chaos：公告 Modal 60%、延遲 40%、假卡死 20%；另外 `DJ-002-*` 的 API 回 503、`DJ-004-01/02` 幽靈寫入），每個 seed 對同一台 ERP 連跑三輪，最後直接查 ERP 的 SQLite：

| | seed 20261218 | seed 7 |
|---|---|---|
| 40 筆正常單 | 40 寫入（API 22、網頁 18） | 40 寫入（API 22、網頁 18） |
| 5 筆重送 | 5 筆 `skipped_idempotent` | 5 筆 `skipped_idempotent` |
| 5 筆壞資料 | 5 筆 FAILED，每筆 ≤ 1 次嘗試、≤ 31 ms、沒開瀏覽器 | 同左（≤ 24 ms） |
| 混沌實際發生 | 降級 19、Modal 關閉 6、假卡死截圖 1 | 降級 19、Modal 關閉 7、假卡死截圖 5、退避 5 |
| 第 1 輪耗時 | 55 秒 | 106 秒 |
| 第 2 輪：同一本地帳本重送 | 45 筆冪等跳過，ERP 0 筆新增 | 同左 |
| 第 3 輪：本地帳本刪掉重送 | 45 筆靠遠端 pre-flight 擋下，ERP 0 筆新增 | 同左 |
| `SELECT external_id, COUNT(*) FROM orders GROUP BY external_id HAVING COUNT(*) > 1` | **0 筆**（ERP 共 40 列、40 個單號） | **0 筆** |

### ERP 改版：網頁熔斷器實測

Mock ERP 以 `ERP_UI_REVISION=2025` 啟動（列表與新增頁的元素 ID 全部改名，見 [docs/blueprint.md](docs/blueprint.md) §4），送 6 筆批發單（必須走網頁）夾 2 筆零售單（API），`cli.py sync`、**Agent 全用預設值**：

| 訂單 | 結果 | 耗時 |
|---|---|---|
| W01、W02、W03 | FAILED：每筆 1 次 API（501）+ 3 次網頁嘗試，選擇器全找不到，各留 3 組截圖；第 3 筆結束時熔斷器 `OPEN` | 約 37 秒／筆 |
| W04、W05、W06 | `CIRCUIT_OPEN`：沒開瀏覽器、沒重試、沒截圖 | **18～20 ms** |
| R01、R02（在熔斷之後） | COMPLETED，走 API | 22～25 ms |

整批 113 秒；沒有熔斷器的話，W04～W06 還要再花約 111 秒，而且結果一樣是失敗。ERP 只多了 2 筆 API 單、零重複。JSON log 依序出現 `browser_structural_failure`（consecutive 1→2→3）、`browser_circuit_open`、3 次 `browser_short_circuited`。

E2E（[tests/e2e/test_browser_breaker_e2e.py](tests/e2e/test_browser_breaker_e2e.py)）用同樣的改版 ERP、真 Chromium，順序 `W01 W02 W03 W04 R01 W05 R02 W06 R03`，斷言第 4 筆起每筆 < 200 ms 且完全沒有瀏覽器嘗試（實測 19～24 ms）、API 單前後都成功、ERP 只有 3 筆 API 單。另外確認 Chaos E2E 裡的假卡死、後台壞掉不會被算成結構性失敗（整合測試對真 ERP 逐一斷言）。

### 刻意搞破壞：失敗存證對得上嗎

| 破壞方式 | 結果 | 存證 |
|---|---|---|
| ERP 改版：新增頁的送出按鈕 ID 從 `btnSubmit` 改成 `btnSend`（`cli.py sync`） | FAILED，`Locator.click: Timeout 12000ms`；ERP 0 筆 | png + html 各 1；截圖裡表單已填好、按鈕看得到，一眼看出是選擇器失效 |
| 瀏覽器逾時設成 100 ms（每次嘗試與每一步） | FAILED，`hard deadline of 0.1s exceeded`；ERP 0 筆 | png + html 各 1 |

兩種都核對過：JSON log `order_result` 的 `artifact_path` 指到的 `.png` 真的存在，`artifact_captured` 事件列出的路徑與磁碟上這個 run 的檔案完全一致，檔名符合 `{run_id}_{order_id}_{timestamp}`，`.png` 檔頭正確，`.html` 第一行記有 run_id、URL 與錯誤原因。

### 除錯紀錄：修掉的問題

1. **公告 Modal 與 locator handler 互搶**。第一次 E2E 有一筆 `Locator.click: Timeout 12000ms exceeded`：送出前程式自己看到 Modal、自己去點「我知道了」，但這個點擊會先觸發已註冊的 `add_locator_handler`，由 handler 搶先關掉 Modal；原本那次點擊就一直等一顆已經隱藏的按鈕。修法是關 Modal 只交給 handler。回歸測試 `test_modal_visible_at_submit_time_does_not_stall` 在舊程式上會重現同樣的逾時。
2. **「點擊是否生效」誤判會造成重複下單**（寫程式時抓到，未進入測試）。原本用 `locator("#divProcessing, #lblMsg.msg-ok").first.wait_for(visible)` 判斷，但 `#divProcessing` 永遠在 DOM 裡，`.first` 固定指到它。如果伺服器回得快、遮罩已收起，就會被當成「點擊沒生效」而再按一次。改成在頁面內直接檢查遮罩的 `display` 和結果的 class：兩者從點擊那一刻起一定有一個成立。
3. **API 查重沒做 URL 編碼，會把別張單當成「已存在」**（灌外部資料前的邊界抽查抓到）。`GET /api/v1/orders/{id}` 直接把單號拼進網址：`PO-7#2` 的 `#` 之後被當成網址錨點，實際查的是 `PO-7`；ERP 回了 PO-7，Agent 就回報 `PO-7#2` 「COMPLETED、已存在、SO-000001」，但它根本沒建立，上游會以為成功。原本的單元測試用 `httpx.MockTransport` 只測過純英數單號，所以沒抓到。修法兩層：單號整段 URL 編碼；GET 回來的 `external_id` 與查詢的不同就不採信，改由瀏覽器列表完全比對（`api_get_id_mismatch`）。回歸測試 `tests/integration/test_special_char_ids.py` 對真的 Mock ERP 跑 `#`、`?`、`/` 三種，換回舊程式會失敗。
4. **`--headed` 起不來**（照「關掉 headless 親眼看」實跑時發現）。Playwright 附帶的 Chromium 有畫面版本在開發機上回 `spawn UNKNOWN`（Windows 錯誤 14001，兩個版本都一樣），無畫面版本正常，所以測試全綠卻沒人發現；當時 11 筆網頁訂單全部 FAILED，但 ERP 仍然 0 重複。加了 `--browser-channel chrome|msedge` 改用電腦上已安裝的瀏覽器，啟動失敗的錯誤訊息（`browser_launch_failed`）也會直接提示這個參數。

## 專案結構

```
mock_erp/     Mock 老 ERP：REST API、2014 風格網頁後台、Chaos 引擎、SQLite、管理端點 /__admin
agent/        orchestrator（決策）、api_client、browser_worker、ledger（冪等帳本）、resilience、observability、report
scenario.py   示範與 E2E 共用的 21 筆混合批次與 chaos 規則
cli.py        demo / sync / serve
tools/        dummyjson_batch.py：把 DummyJSON 公開購物車轉成 50 筆壓測批次（只用標準函式庫）
samples/      dummyjson_50.json：產出的壓測批次
tests/        unit（不連網）、integration（真 ERP + Chromium）、e2e（Chaos Mode 三輪；ERP 改版觸發網頁熔斷器）
docs/         blueprint.md：狀態機、決策表、schema
artifacts/    failures/（截圖與 DOM）、logs/（JSON log）
```

## 已知限制

- 依序處理訂單（單一瀏覽器）。要水平擴充就開多個 Agent 行程共用帳本；租約保證同一張單同時只有一個行程在處理。
- 行程在「確認租約」與「送出」之間被整個凍結（例如電腦休眠）超過租約時間時，醒來仍可能送出；ERP 不認得租約，無法代為拒絕。
- 頁面主執行緒若被 JS 無窮迴圈卡死，`page.content()` 沒有 timeout 可設；目前的混沌只模擬「後端不回應」型的卡死。
- Mock ERP 的 `/__admin` 是給測試與示範用的控制面，用 `ERP_ADMIN_ENABLED=0` 關閉。
- 網頁熔斷器開啟前，前 3 筆網頁訂單仍要各自把重試用完（預設每筆約 37 秒）；熔斷器的狀態只存在這次 run 的記憶體裡，下一次 run 會從關閉狀態重新開始。按鈕找不到時，該次嘗試會保守地標成「可能已送出」，下一次嘗試前一定先 pre-flight。
- `tests/unit/test_orchestrator.py` 的決策邏輯測試用的是假的 ERP / API / 瀏覽器（FakeErp、FakeApi、FakeWorker）；瀏覽器行為只由 `tests/integration`（真 ERP 子行程 + 真 Chromium）和 `tests/e2e` 證明，這兩層沒有注入任何替身。

## 授權

[MIT License](LICENSE)。範例資料 `samples/dummyjson_50.json` 由 [DummyJSON](https://dummyjson.com) 的公開假資料轉換而來。
