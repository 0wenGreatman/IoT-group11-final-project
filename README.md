# IoT Group 11 — 敲門人臉辨識門禁系統

IM5032 物聯網實務應用期末專案（第 11 組）。LINE 官方帳號：叩叩！開門小幫手。

SW-420 偵測敲門後，Raspberry Pi 4 喚醒相機，偵測到人臉才拍照，並以 Pi 的 CPU 執行 YuNet／SFace 辨識，實機採用 `0.650` 門檻。辨識為主人時直接進入開門流程。訪客的照片經 AWS 推播到所有主人的 LINE，以系統收到的第一筆審核回覆為準。按「允許」才會替該訪客開門，按「拒絕」或 300 秒沒回覆則顯示拒絕訊息。等待審核期間 Pi 仍可處理新的敲門，兩次訪客推播預設間隔至少 30 秒。

展示門的實際致動器是 28BYJ-48 步進馬達與 ULN2003 驅動板。提案曾列 SG90 與 NCS2，實作差異與驗收狀態見[交付說明](docs/交付說明.md)。

## 功能

**門口（Raspberry Pi）**

- **主人直接進門**：敲門後在 Pi 本機比對人臉，是主人就開門，8 秒後自動上鎖。不經過雲端，斷網也能用。
- **誤觸發不打擾人**：拍不到臉、或人臉模型找不到臉時，不通知、不記錄。
- **LCD 提示**：ACCESS GRANTED、VISITOR WAITING、NICE TRY 等英文訊息。門開著的 8 秒內固定顯示 ACCESS GRANTED，不會被其他流程蓋掉。
- **門閂保護**：步進馬達出錯時記錄停在哪個階段；扣回失敗後不再動作，直到人工檢查插銷位置。
- **Demo 預覽**：`--preview` 在瀏覽器看即時畫面，`--preview-overlay` 再疊上人臉框與主人相似度。

**遠端審核（AWS＋LINE）**

- **訪客通知**：照片推播到所有主人的 LINE，附「允許／拒絕」按鈕。照片存在私有 S3，只用限時網址給 LINE 讀取。
- **第一個按的人為準**：多位主人同時收到通知，以最先寫入 S3 的決定為準；後按的人會收到「已由某某決定」，其他主人也會收到通知。
- **不用原地等**：送出請求後 Pi 立刻回到等待敲門，可同時有多位訪客在等；30 秒內重複敲門只記錄、不重複推播。
- **逾時通知**：300 秒沒人回應，門維持上鎖，LINE 通知主人。
- **門開過就收尾**：插銷真的退出後，其他還在等的訪客請求一併取消，舊按鈕再按會回覆「門已經為其他人打開過了」；開門失敗時則不取消。
- **舊指令不會誤開門**：Pi 只接受「這次敲門、還沒過期、還沒用過」的指令。

**紀錄與查詢**

- **事件紀錄**：每次敲門在 S3 留下照片 `events/<event_id>.jpg` 與紀錄 `events/<event_id>.json`。
- **LINE 查詢**：主人在一對一聊天室用圖文選單或輸入「紀錄」，查看最近的敲門卡片（照片、時間、結果、由誰決定），可篩選與翻頁。詳見下方〈LINE 查詢敲門紀錄〉。

**已知限制**：沒有活體偵測，拿照片可能冒充主人；Pi 斷線時主人按下的指令會遺失（門保持上鎖，不會誤開）。

## 資料夾結構

```
.
├─ README.md
├─ requirements.txt        筆電與 Pi 共用的 Python 套件
├─ .env.example            .env 範本（複製成 .env 後填寫）
├─ .env                    ❌ 不上傳：AWS profile、LINE token
├─ certs/                  ❌ 不上傳：AWS IoT 裝置憑證與私密金鑰
├─ pi/                     在 Raspberry Pi 上執行
│  ├─ knock_capture.py     主程式：敲門 → 拍照 → 辨識 → 開門／詢問主人
│  ├─ camera_preview.py    Demo 的瀏覽器即時相機預覽
│  ├─ face_overlay.py      預覽畫面上的人臉框與主人相似度（--preview-overlay）
│  ├─ owner_face.py        主人人臉註冊與比對（YuNet + SFace）
│  ├─ smart_door_cloud.py  連 AWS：上傳照片、處理非同步審核、寫事件紀錄
│  ├─ door_io.py           LCD 顯示與門閂（28BYJ-48＋ULN2003）控制
│  ├─ stepper_test.py      步進馬達接線、半步序列與桌面測試
│  ├─ latch_check.py       裝上門閂模型後，測一次「退出插銷 → 扣回」
│  ├─ lcd_driver.py        LCD1602 的 I2C 驅動
│  ├─ lcd_check.py         LCD 測試
│  └─ capture_photo.py     相機測試
├─ tools/                  在筆電上執行的測試工具
│  ├─ test_pi_cloud.py     不用硬體，模擬 Pi 的訪客流程（可 --loop 連續測）
│  ├─ mqtt_test.py         測試 IoT Core 收發
│  ├─ line_history_preview.py 用 S3 真實紀錄預覽 LINE 敲門紀錄卡片（不動 Lambda）
│  └─ line_rich_menu.py    建立／移除主人專用的 LINE 圖文選單
├─ tests/                  自動測試（不需硬體、AWS 或 LINE），見〈測試〉
│  ├─ test_latch_event.py  門閂、審核與事件紀錄（假的馬達、MQTT、S3）
│  ├─ test_face_overlay.py 預覽畫框（不需相機）
│  └─ test_webhook_history.py LINE 敲門紀錄查詢（假的 S3、LINE）
├─ cloud/                  部署在 AWS 上的內容（主控台手動部署）
│  ├─ lambda/smart-door-push/lambda_function.py     ⚠ 同名：IoT Rule 觸發，推播 LINE
│  ├─ lambda/smart-door-webhook/lambda_function.py  ⚠ 同名：LINE webhook，發 lock/cmd
│  ├─ line/rich_menu.png   LINE 圖文選單圖片（2500×843）
│  ├─ policies/            IAM 與 IoT 政策 JSON
│  └─ test-events/         Lambda 主控台用的測試事件
└─ docs/                  提案原檔與正式交付說明
```

兩支 Lambda 在 AWS 上的檔名都必須是 `lambda_function.py`，以資料夾名稱（與 Lambda 函式名稱相同）區分。

## 筆電與 Pi 的檔案位置

筆電保留 GitHub 的 repo 結構。Pi 實機將 GitHub 的 `pi/` 內容放在 `final-project/` 直下，`knock_capture.py`、`door_io.py`、`stepper_test.py`、`models/` 和 `certs/` 都在同一層。Pi 的啟動指令會明確指定 `AWS_PROFILE` 及憑證路徑。

| 項目 | 位置 | 筆電 | Pi |
|---|---|---|---|
| IoT 憑證 | `certs/` | `<repo>/certs/` | `final-project/certs/` |
| `.env` | 本機設定 | `<repo>/.env` | Demo 指令以 `AWS_PROFILE=smart-door` 選擇 AWS profile |
| AWS profile `smart-door` | `~/.aws/credentials` | smart-door-manager 的金鑰 | smart-door-rpi 的金鑰 |
| MQTT client ID | 程式內建 | `smart-door-laptop`（tools） | `smart-door-rpi` |

`certs/` 需要的檔案（AWS IoT 主控台建立 Thing `smart-door-rpi` 時下載）：

```
certs/AmazonRootCA1.pem
certs/<id>-certificate.pem.crt
certs/<id>-private.pem.key
```

## 安裝

### 1. 取得專案與設定 AWS profile

```bash
git clone <repo-url> && cd IoT-group11-final-project
cp .env.example .env            # 筆電使用。Windows 可執行 copy .env.example .env
```

依上表放置三個憑證檔。Pi 若是從完整 clone 安裝，完成套件安裝後將 `pi/` 下的程式放至實機的 `final-project/`。

設定 AWS profile `smart-door`（有 AWS CLI 時）：

```bash
aws configure --profile smart-door   # 區域填 ap-southeast-2
```

沒有 AWS CLI 時，手動建立 `~/.aws/credentials`（Windows：`C:\Users\<你>\.aws\credentials`）：

```ini
[smart-door]
aws_access_key_id = ...
aws_secret_access_key = ...
```

### 2. 筆電

```bash
pip install -r requirements.txt
```

### 3. Raspberry Pi（Raspberry Pi OS Bookworm）

```bash
sudo apt install python3-picamera2 python3-gpiozero python3-smbus2 opencv-data
python3 -m venv --system-site-packages ~/smart-door-venv   # 要加 --system-site-packages 才看得到 picamera2
source ~/smart-door-venv/bin/activate
pip install -r requirements.txt
python -c "import cv2; print(cv2.__version__)"   # owner_face.py 需要 4.8 以上
# 低於 4.8 時：pip install "opencv-python-headless>=4.8"
```

在 Pi 上將 YuNet、SFace 模型放進 `final-project/models/`（`yunet.onnx`、`sface.onnx`）。套件安裝指令在有 `requirements.txt` 的資料夾執行。LCD 驅動 `lcd_driver.py` 和主程式放在同一層。

## 執行

### 筆電，在 repo 根目錄

```bash
# 筆電：模擬一次訪客敲門（手機會收到照片與按鈕）
python tools/test_pi_cloud.py photo.jpg
python tools/test_pi_cloud.py photo.jpg --loop      # Enter = 一次敲門，q 離開

# 筆電：測試 IoT Core 收發
python tools/mqtt_test.py
```

### Raspberry Pi，在 `final-project/`

```bash
source "$HOME/smart-door-venv/bin/activate"

# 測試相機、LCD 與敲門感測器
python capture_photo.py /tmp/group11-camera-test.jpg
python lcd_check.py --address 0x27
python knock_capture.py --probe
```

結束探測後再啟動主程式。若需重新建檔，從 repo 外提供照片路徑。建檔結果預設存於 `~/.local/share/group11/owner_faces.npy`。

```bash
python owner_face.py enroll "$HOME/owner-photos/owner1.jpg" "$HOME/owner-photos/owner2.jpg" "$HOME/owner-photos/owner3.jpg"
```

下例沿用 Notion Demo 的 `low`，請依感測器實測選 `low` 或 `high`。Demo 的 LCD 位址已確認為 `0x27`。

```bash
knock_active=low

# 本機辨識與 LCD 提示
python knock_capture.py --active "$knock_active" --identify --lcd-address 0x27

# 正式 Demo，啟用 AWS、LINE 與實體門閂
AWS_PROFILE=smart-door python knock_capture.py \
  --active "$knock_active" --identify --lcd-address 0x27 \
  --stepper --cloud --certs-dir ./certs
```

使用 `--stepper` 前，先讓模型門關好並確認插銷已扣住。門閂沿用 `stepper_test.py` 的行程，反轉退出插銷、停 8 秒，再正轉扣回。馬達依步數控制，開關位置請目視確認。遇到 `LATCH ERROR` 時確認插銷位置，再從扣住的位置重啟。省略 `--stepper` 時，程式會在終端機顯示模擬動作。

### Demo 的瀏覽器預覽

把 `pi/knock_capture.py` 和 `pi/camera_preview.py` 一起同步到 Pi 的 `final-project/`。先停止正在使用相機的程式，再在該資料夾啟動 Demo。

```bash
source "$HOME/smart-door-venv/bin/activate"
knock_active=low  # 沿用已實測的 low 或 high。
AWS_PROFILE=smart-door python knock_capture.py \
  --active "$knock_active" --identify --lcd-address 0x27 \
  --stepper --cloud --certs-dir ./certs --preview
```

預設透過 SSH 轉送觀看。在 VS Code Remote SSH 的 **Ports** 面板選 **Forward a Port**，輸入 `8000`，再用筆電瀏覽器開啟面板顯示的本機網址。通常是 [http://127.0.0.1:8000/](http://127.0.0.1:8000/)。

要讓同一可信區域網路的展示電腦直接觀看，可在啟動指令加上 `--preview-host 0.0.0.0`，並在瀏覽器開啟 `http://<Pi 的區網 IP>:8000/`。

啟用 `--preview` 時相機持續取像。瀏覽器的畫面在記憶體中更新，敲門事件才會觸發拍照與辨識。一般敲門喚醒模式可省略 `--preview`。

再加上 `--preview-overlay`，預覽畫面會為每張臉畫框並標示主人相似度，例如 `Owner 0.82 >= 0.65`（綠框）、`Visitor 0.41 < 0.65`（橘框），尚未比對的臉為灰框，左下角顯示每秒偵測次數。人臉偵測約每秒 5 次、主人比對約每秒 2 次，在背景執行緒運作；敲門處理期間暫停，不影響開門流程。上傳到 S3 與 LINE 的照片維持原圖。若畫面明顯卡頓，可調低 `pi/face_overlay.py` 開頭的 `DETECT_HZ`、`COMPARE_HZ`。

## LINE 查詢敲門紀錄

主人可在 LINE 官方帳號的一對一聊天室點「敲門紀錄」「今天」，或輸入「紀錄」「查詢」。Webhook 會從 S3 讀取 `events/*.json`，依紀錄寫入時間由新到舊回覆一則可左右滑動的卡片，每頁最多 8 筆，包含照片、敲門時間、結果與審核人。可選「最近紀錄」「今天」「只看訪客」「拒絕／沒回應」或「更早的紀錄」。「今天」以台灣時間的敲門日期判斷。

只接受 `LINE_OWNER_USER_IDS` 名單內的主人私訊，也支援單一 `LINE_OWNER_USER_ID`。群組和多人聊天室無法查詢。圖文選單只綁給主人。Pi 不需要修改。

照片連結預設 5 分鐘後失效，過期後可重新查詢。請勿轉傳卡片或分享含個資的預覽輸出。S3 保留期限需另行設定。

### 部署順序

1. 確認筆電與 Lambda 角色可以列出 `events/`，並讀取事件、照片和審核結果。新增的 `s3:ListBucket` 權限範例見 `cloud/policies/`。
2. 預覽會讀取真實 S3 紀錄，並將卡片交給 LINE 驗證。使用 `--send` 前請確認收件人。多位主人時，指定名單內的 `--to` 或在本機設定 `LINE_OWNER_USER_ID`。
   ```bash
   python tools/line_history_preview.py           # 用真實紀錄產生卡片，交給 LINE 檢查格式
   python tools/line_history_preview.py --send    # 推送給指定或唯一的主人
   ```
3. 部署 `smart-door-webhook`，並把逾時（Timeout）調成 10 秒。部署後先實際跑一次「允許」與「拒絕」。
4. 若需保留 30 天，請先確認舊資料可以刪除，再針對 `events/` 和 `decisions/` 兩個前綴分別設定 S3 生命週期規則，讓目前版本在 30 天後過期。啟用版本控制的儲存貯體需另確認舊版本的保留設定。
5. 建立圖文選單：`python tools/line_rich_menu.py create`（`status` 查看、`remove` 移除）。

## MQTT 介面

| Topic | 方向 | 內容 |
|---|---|---|
| `lock/event` | Pi → 雲端 | 訪客審核請求含 `event_id`、`type: stranger`、`s3_key`、`ts`、`deadline` |
| `lock/event` | Pi → 雲端 | 逾時通知含 `event_id`、`type: timeout`、`ts` |
| `lock/event` | Pi → 雲端 | 門已為主人或其他訪客打開，取消其餘等待中的請求：`event_id`、`type: superseded`、`ts` |
| `lock/cmd` | 雲端 → Pi | `{"event_id", "action": "allow" \| "deny"}` |

雲端模式上傳的照片存為 `events/<event_id>.jpg`，結果存為 `events/<event_id>.json`。`result` 可能為 `owner`、`allowed`、`denied`、`timeout`、`superseded`（門已為其他人打開而取消）、`upload_failed`、`publish_failed` 或 `cooldown`。審核按鈕的「誰先按」記在 `decisions/<event_id>.json`。冷卻期間的訪客事件只寫入結果，`photo` 為 `null`。

`latch_opened` 與 `latch_relocked` 分別表示退出與扣回的步進指令是否完成。馬達錯誤另記 `latch_error_stage` 與 `latch_error`，開門結果與機械位置仍以現場目視驗收為準。拒絕、逾時和無馬達模擬的兩個行程欄位皆為 `false`。舊事件可能只有 `latch_opened`。

## 雲端設定一覽

| Lambda | 觸發 | 環境變數 | 逾時 |
|---|---|---|---|
| `smart-door-push` | IoT Rule `smart_door_event`（`SELECT * FROM 'lock/event'`） | `LINE_CHANNEL_ACCESS_TOKEN`、`LINE_OWNER_USER_IDS`、`S3_BUCKET` | 10 秒 |
| `smart-door-webhook` | API Gateway `smart-door-api`，路由 `POST /webhook` | `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_OWNER_USER_IDS`、`IOT_ENDPOINT`、`S3_BUCKET`；選填 `NOTIFY_OTHERS`、`URL_EXPIRES` | 10 秒 |

兩支 Lambda 的執行角色為 `smart-door-lambda-role`，內嵌政策見 `cloud/policies/iam-smart-door-lambda-policy.json`（讀取 S3、列出 `events/`、寫入與刪除 `decisions/`、發布 `lock/cmd`）。筆電與 Pi 的 IAM user 政策、IoT policy 也在同一資料夾。LINE Developers 的 Webhook URL 為 API Gateway 網址加上 `/webhook`；LINE 官方帳號後台需開啟 Webhook、關閉自動回應訊息。

## 測試

自動測試不需要硬體、AWS 或 LINE，在 repo 根目錄執行（需要 Python 3.11 以上）：

```bash
python -m unittest tests.test_latch_event tests.test_face_overlay tests.test_webhook_history
```

| 測試 | 涵蓋內容 |
|---|---|
| `tests.test_latch_event` | 主人、訪客允許、拒絕、逾時、上傳及推播失敗、推播冷卻；門開後取消其他等待中的訪客、開門失敗不取消；各階段馬達失敗的事件紀錄 |
| `tests.test_face_overlay` | 預覽畫框的繪製與背景偵測 |
| `tests.test_webhook_history` | LINE 紀錄查詢的排序、翻頁、篩選、台灣時間、只限主人、簽章驗證、照片連結時效，以及允許／拒絕按鈕仍以第一個為準 |

實機前的手動測試：`tools/mqtt_test.py`（IoT Core 收發）、`tools/test_pi_cloud.py`（不用硬體跑一次訪客審核）、`tools/line_history_preview.py`（用真實紀錄預覽查詢卡片）。

## 交付前檢查

先跑一次〈測試〉的自動測試。提交前以 `git status --short` 和 `git diff --cached --name-only` 檢查提交範圍，排除 `.env`、AWS 憑證與私鑰、IAM 存取金鑰、訪客照片、建檔原始照片和人臉資料。
