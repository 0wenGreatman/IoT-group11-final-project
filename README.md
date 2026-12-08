# IoT Group 11 — 敲門人臉辨識門禁系統

SW-420 偵測敲門後，Raspberry Pi 拍照並在本機辨識。辨識為主人時直接進入開門流程。訪客的照片經 AWS 推播到主人的 LINE，主人按「允許」才進入開門流程，按「拒絕」或 300 秒沒回應則顯示拒絕訊息。啟用雲端模式後，拍到人臉的事件會將照片與結果上傳到 S3。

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
│  ├─ owner_face.py        主人人臉註冊與比對（YuNet + SFace）
│  ├─ smart_door_cloud.py  連 AWS：上傳照片、發 lock/event、等 lock/cmd、寫紀錄
│  ├─ door_io.py           LCD 顯示與門閂（28BYJ-48＋ULN2003）控制
│  ├─ stepper_test.py      步進馬達接線、半步序列與桌面測試
│  ├─ lcd_driver.py        LCD1602 的 I2C 驅動
│  ├─ lcd_check.py         LCD 測試
│  └─ capture_photo.py     相機測試
├─ tools/                  在筆電上執行的測試工具
│  ├─ test_pi_cloud.py     不用硬體，模擬 Pi 的訪客流程（可 --loop 連續測）
│  ├─ mqtt_test.py         測試 IoT Core 收發
│  ├─ line_visitor_push.py 直接測 LINE 推播
│  └─ simulate_door.py     流程邏輯模擬（不連雲端）
├─ cloud/                  部署在 AWS 上的內容（主控台手動部署）
│  ├─ lambda/smart-door-push/lambda_function.py     ⚠ 同名：IoT Rule 觸發，推播 LINE
│  ├─ lambda/smart-door-webhook/lambda_function.py  ⚠ 同名：LINE webhook，發 lock/cmd
│  ├─ policies/            IAM 與 IoT 政策 JSON
│  └─ test-events/         Lambda 主控台用的測試事件
└─ docs/
```

兩支 Lambda 在 AWS 上的檔名都必須是 `lambda_function.py`，以資料夾名稱（與 Lambda 函式名稱相同）區分。

## 筆電與 Pi 共用的設定方式

**所有程式都從 repo 根目錄找 `certs/` 和 `.env`**，筆電和 Pi 的放法完全相同，只有 AWS profile 裡的金鑰不同。

| 項目 | 位置 | 筆電 | Pi |
|---|---|---|---|
| IoT 憑證 | `<repo>/certs/` | 相同三個檔案 | 相同三個檔案 |
| `.env` | `<repo>/.env` | 相同內容 | 相同內容 |
| AWS profile `smart-door` | `~/.aws/credentials` | smart-door-manager 的金鑰 | smart-door-rpi 的金鑰 |
| MQTT client ID | 程式內建 | `smart-door-laptop`（tools） | `smart-door-rpi` |

`certs/` 需要的檔案（AWS IoT 主控台建立 Thing `smart-door-rpi` 時下載）：

```
certs/AmazonRootCA1.pem
certs/<id>-certificate.pem.crt
certs/<id>-private.pem.key
```

## 安裝

### 1. 共用步驟（筆電、Pi 都做）

```bash
git clone <repo-url> && cd IoT-group11-final-project
cp .env.example .env            # Windows: copy .env.example .env，再填入 LINE 設定
# 把三個憑證檔放進 certs/
```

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

請將 YuNet、SFace 模型放進 `pi/models/`（`yunet.onnx`、`sface.onnx`）。LCD 驅動已隨專案放在 `pi/lcd_driver.py`。

## 執行（一律在 repo 根目錄）

```bash
# 筆電：模擬一次訪客敲門（手機會收到照片與按鈕）
python tools/test_pi_cloud.py photo.jpg
python tools/test_pi_cloud.py photo.jpg --loop      # Enter = 一次敲門，q 離開

# 筆電：測試 IoT Core 收發
python tools/mqtt_test.py

# Pi：測試相機、LCD 與敲門感測器
python pi/capture_photo.py test.jpg
python pi/lcd_check.py --address 0x27
python pi/knock_capture.py --probe

# Pi：主人人臉註冊
python pi/owner_face.py enroll owner1.jpg owner2.jpg owner3.jpg

# Pi：本機辨識與 LCD 提示
python pi/knock_capture.py --active high --identify --lcd-address 0x27

# Pi：本機辨識、LCD 與實體門閂
python pi/knock_capture.py --active high --identify --lcd-address 0x27 --stepper

# Pi：正式運作
python pi/knock_capture.py --active high --identify --cloud --lcd-address 0x27 --stepper
```

`--active` 與 `--lcd-address` 依實測調整。

使用 `--stepper` 前，先讓模型門關好並確認插銷已扣住。門閂沿用 `stepper_test.py` 的行程，反轉退出插銷、停 8 秒，再正轉扣回。馬達依步數控制，開關位置請目視確認。遇到 `LATCH ERROR` 時確認插銷位置，再從扣住的位置重啟。省略 `--stepper` 時，程式會在終端機顯示模擬動作。

## MQTT 介面

| Topic | 方向 | 內容 |
|---|---|---|
| `lock/event` | Pi → 雲端 | `{"event_id", "type": "stranger", "s3_key": "events/<id>.jpg", "ts"}` |
| `lock/cmd` | 雲端 → Pi | `{"event_id", "action": "allow" \| "deny"}` |

雲端模式的照片存為 `events/<event_id>.jpg`，結果存為 `events/<event_id>.json`。`result` 可能為 `owner`、`allowed`、`denied`、`timeout`、`upload_failed` 或 `publish_failed`。

## 不可上傳到 git

`.env`、`certs/`、IAM 存取金鑰 `.csv`。commit 前先執行 `git status` 確認它們沒有出現。
