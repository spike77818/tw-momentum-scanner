# 右側追強動能 · 選股訊號儀表板

每個交易日收盤後，GitHub 會自動：

1. 從證交所抓上市股票行情（第一次會回補約 3 個月，之後每天只抓新的一天）
2. 檢查大盤濾網：加權指數是否站上 20 日線
3. 找出「突破 20 日高 + 爆量 2 倍 + 漲 2% 以上 + 站上 20 日線」的股票，算出建議停損價和建議股數
4. 檢查你在 `holdings.csv` 填的持倉：賺錢後停損上移到 10 日線，跌破就提醒「明日賣出」
5. 更新手機看的網頁儀表板

**只產生訊號，不會下單。** 要不要買賣由你自己決定。

## 第一次設定（約 10 分鐘，手機瀏覽器也能做）

1. 到 github.com 註冊／登入，右上角「+」→ **New repository**，名稱例如 `tw-momentum-scanner`，選 **Public**（免費帳號要 Public 才能開網頁），按 Create。
2. 在新 repo 頁面按 **uploading an existing file**，把這個資料夾裡的所有檔案拖進去後 Commit。
   - `.github/workflows/scan.yml` 是隱藏資料夾，網頁上傳有時會漏掉。如果上傳後沒看到 `.github` 資料夾，就按 **Add file → Create new file**，檔名輸入 `.github/workflows/scan.yml`，把檔案內容貼上。
3. **Settings → Actions → General**，最下面 Workflow permissions 選 **Read and write permissions** → Save。
4. **Actions** 分頁 → 左邊「每日收盤掃描」→ **Run workflow**，先手動跑一次（第一次要回補資料，約 5 分鐘）。
5. 跑成功（綠色勾勾）後，**Settings → Pages**，Source 選 **Deploy from a branch**，Branch 選 `main`、資料夾選 `/docs` → Save。
6. 一兩分鐘後網址會是 `https://你的帳號.github.io/tw-momentum-scanner/`，加到手機主畫面就好。

之後每個交易日台灣時間約 15:20 自動更新（GitHub 排程有時會晚 10～30 分鐘）。

## 填入持倉

編輯 `holdings.csv`（在 GitHub 網頁點檔案 → 鉛筆圖示），一檔一行：

```
code,shares,cost,entry_date,initial_stop
2454,120,1320,2026-10-27,1230
3017,210,905,2026-11-04,
```

- `entry_date` 進場日（算持有天數），可留空
- `initial_stop` 初始停損，留空就用成本 -7%
- 存檔後會自動重算一次

## 調整條件

改 `config.json`：

| 欄位 | 意思 | 預設 |
|---|---|---|
| capital | 總資金（算建議股數用） | 1000000 |
| risk_per_trade_pct | 每筆最多賠總資金幾 % | 1.0 |
| max_positions | 最多同時持有幾檔 | 5 |
| breakout_lookback | 突破幾日高點 | 20 |
| volume_ratio_min | 成交量至少是 20 日均量幾倍 | 2.0 |
| min_change_pct | 當日漲幅至少幾 % | 2.0 |
| min_price | 最低股價 | 10 |
| min_avg_value_million | 20 日平均成交金額至少幾百萬 | 50 |
| stop_max_pct | 停損最多離進場價幾 % | 7.0 |
| trail_ma | 獲利後停損上移到幾日均線 | 10 |
| market_ma | 大盤濾網用幾日均線 | 20 |
| watch_within_pct | 離前高幾 % 內列入觀察 | 3.0 |

## 限制

- 只掃上市普通股，不含上櫃、興櫃、ETF。
- 資料來自證交所網站；如果證交所擋掉 GitHub 的連線，Actions 會顯示紅色失敗，到 Actions 分頁點進去看紀錄。
- 這是依規則產生的訊號，不是投資建議。
