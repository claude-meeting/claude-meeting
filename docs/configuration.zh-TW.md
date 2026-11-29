# 進階設定

[English](configuration.md) · [简体中文](configuration.zh-CN.md) · [回到說明](../README.zh-TW.md)

大部分人只需要 App 的設定視窗（選單列圖示 →「設定…」）。這一頁是其他所有設定。

## 設定檔

`~/.config/meeting-copilot/config.toml` 會覆蓋 [`app/config.example.toml`](../app/config.example.toml) 的預設值（每個設定都有說明）。常用的：

| 區段 | 內容 |
|---|---|
| `[user]` | 你的名字、別人怎麼稱呼你（用來判斷「問我的問題」）、語言：`zh-TW`（繁體中文）、`zh-CN`（簡體中文）或 `en`（筆記、回答、通知和語音辨識都跟著它；空白＝依 macOS 語言） |
| `[autopilot]` | 自動錄音開關、開始／停止的等待秒數、要忽略的 App、`manual_mode`：「開始錄音」用哪個模式（`auto`；`room` 實體會議與手機擴音；`call`）；錄不到通話聲音時：`call_audio_lost_secs`、`call_audio_restarts`（每場通話重新開始錄音幾次）、`fill_call_gaps`（會後把即時逐字稿漏掉的通話內容補上） |
| `[copilot]`／`[explain]` | 模型、整理頻率、回答長度、網路查證 |
| `[llm]` | 誰來寫筆記與回答：你的 Claude 訂閱（預設），或任何 OpenAI 相容格式的服務 |
| `[bilingual]` | 雙語，三項各自開關（預設都開）：`answers`（用別的語言問的問題：先給那個語言、可以照著念的回答，再給你的語言的對照）、`subtitles`（別人說別的語言時，翻成你的語言放在那句下面）、`notes`（摘要、待辦決策等項目與名詞解釋再用第二語言寫一次）；`second_language`：`auto`（預設：中文與英文互為第二語言，會議不是用你的語言時才多寫；大家都說你的語言時不多寫）或 `en`、`zh-TW`、`zh-CN`，選了每場會議都用。雙語功能在中文與英文之間運作 |
| `[notify]` | 要顯示哪些通知、音效、最短間隔；勿擾（`dnd_*`，見下方） |
| `[audio]` | 固定麥克風，避免會議中藍牙耳機連上就被切走 |
| `[screen]` | 畫面擷取開關、所有螢幕／主螢幕／單一 App、是否把截圖給模型 |
| `[voice]` | 聲紋驗證與門檻 |
| `[retention]` | 錄音、截圖、筆記、逐字稿保留天數（0＝永久） |
| `[asr]` | 語音辨識模型（`auto` 依語言選）、麥克風音量門檻、`language` 會議說的語言：`auto`（預設：先用你的語言，再跟著最近幾句說的是中文還是英文切換）、`zh`、`en`、`mixed`（中英夾雜：告訴模型英文單字照英文寫） |
| `[paths]` | 會議資料夾、Minutes、Claude Code 的位置 |
| `[privacy]` | 告知與會者的提醒、要不要保存其他人的聲紋 |

改完要重啟助手（設定視窗會自動做）。改了 `[user] language`、`[audio]`、`[privacy]` 或 `[paths]`，請再跑一次設定精靈（選單 →「設定精靈…」）：語言決定語音辨識模型，其餘會同步到 Minutes 的設定。

## 勿擾

勿擾開啟時，不跳任何通知、不發出任何聲音，連助手自己的通知也一樣（錄音開始或停止、通話聲音中斷、筆記暫停、會議紀錄完成…）。內容照樣寫進即時筆記；出問題時改成安靜地顯示在選單和即時筆記視窗的最上方（保留 15 分鐘）。「會議紀錄完成」會先留著（助手重新啟動也不會遺失），勿擾結束時再通知，不論等多久；有好幾則時合成一則。Minutes 自己的「處理完成」通知已在 Minutes 的設定裡關掉（由設定精靈處理）：安裝這個版本之後寫出的每一份會議紀錄，不管錄音是誰開始的，都由助手通知一次，而且會遵守勿擾。摘要寫好才會說「完成」；摘要寫失敗時會再試幾次（等模型又連得上時），還是失敗就改成通知「會議已錄好，但摘要沒寫成」。

| `[notify]` 的設定 | 預設 | 內容 |
|---|---|---|
| `dnd_mode` | `"auto"` | `"auto"`：`dnd_auto_when` 的情況發生時關閉，結束後恢復。`"manual"`：用選單和即時筆記視窗上方的開關（切到自動再切回來時，開關會回到關閉） |
| `dnd_auto_when` | `["sharing", "room", "presenting"]` | `sharing`：在通話軟體或瀏覽器分享你的畫面；`room`：錄的是現場模式會議，直到會議和它最後的筆記、回答都結束後 30 秒（通話因為聲音中斷暫時改成現場模式的不算）；`presenting`：Keynote 或 PowerPoint 全螢幕播放簡報 |
| `dnd_auto_allow` | `[]` | 自動關閉時仍要通知的類別；會出現在別人看得到的畫面上 |
| `dnd_manual_allow` | `[]` | 用開關關閉時仍要通知的類別 |
| `sharing_titles` | `[]` | 其他代表「正在分享畫面」的視窗標題（標題的一部分，不分大小寫），補內建清單沒有的 App（只有一個標題時不加中括號也可以） |

例外可以選的類別：`types` 的各種內容（`heard_name`、`question_to_me`、`mention`、`my_todo`、`explain`、`decision`、`deadline`、`risk`、`other_todo`），加上 `recording`（錄音開始、停止、告知與會者提醒、模式切換、通話聲音回來、錄音裝置切換）、`problem`（錄音或停止失敗、通話聲音中斷、筆記暫停、即時轉錄停止、沒有螢幕錄製權限、Minutes 工作失敗、找不到會議檔）、`done`（會議紀錄完成，或錄好了但沒有摘要）。

分享畫面與簡報是錄音時由畫面擷取小工具看螢幕上的視窗判斷的；錄音結束後，只有結束時看到的分享還在繼續時才會繼續看（見下文）。除此之外沒在錄音時、`[screen] enabled = false`、或 `[asr] live = false`（畫面擷取跟著即時轉錄一起跑）時都偵測不到。它每 3 秒看一次；漏看幾次時，30 秒內看到的分享仍然算數。畫面擷取已經在跑、或正在為剛開始的錄音啟動時，這場錄音一開始的通知（錄音開始、告知與會者提醒）會等第一次看完螢幕，最多 20 秒，再決定通知或略過；確定不會有畫面擷取時就不等。錄音結束時如果畫面還在分享，會繼續只看螢幕，直到分享結束（最多 2 小時），會後的通知才不會出現在分享的畫面上。它找的視窗標題取自各 App 公開的字串與使用者回報，沒有逐一在每個 App、每個版本上確認過；分享列被你隱藏時看不到，在視窗裡或瀏覽器裡播放的簡報也看不到。瀏覽器只認它的分享列（標題帶有分享文字的小視窗），標題提到分享的分頁不算。沒有「螢幕錄製」權限時讀不到任何視窗標題，什麼都偵測不到。可以用 `sharing_titles` 補標題，或改用手動模式。

## 改用其他模型

筆記與回答預設由你的 Claude 訂閱產生。要改用別的服務，在「設定」→「筆記與回答用的模型」選「其他服務」，填網址、模型名稱和金鑰，按「測試連線」確認後儲存。也可以直接改設定檔：

```toml
[llm]
provider = "openai"                       # 任何支援 OpenAI 相容格式的服務
base_url = "https://api.deepseek.com/v1"  # 服務的網址，到 /v1 為止；本機模型例如 "http://localhost:11434/v1"
model = "deepseek-chat"                   # 那個服務上的模型名稱
fast_model = ""                           # 選填：較快、較便宜的模型，用來每幾秒檢查新句子有沒有問題
vision = false                            # 模型看得懂圖片時設 true，才會送出畫面截圖
```

金鑰放在 `~/.config/meeting-copilot/api_key`（只有一行；本機模型不需要），或設定環境變數 `MEETING_COPILOT_API_KEY`。改完重啟助手。

- 用哪個模型、效果如何，由你自己選擇與負責；提示詞是以 Claude 調校的。
- 改用其他服務後，會議的逐字稿與畫面文字會送到那個服務。
- 這種方式沒有「用網路搜尋查證回答」；`vision = false` 時也不會從畫面辨識發言者（仍會用聲音辨識）。

## 指令列

Mac App 的引擎在 `~/Library/Application Support/Meeting Copilot/engine`（用指令稿安裝的是 `~/meeting-copilot`），以下寫成 `$ENGINE`。用純文字看即時筆記時，字幕出現在它寫進來的位置（原句之後幾行），行尾帶著原句的編號（`<!--#…-->`，App 裡看不到）。

```bash
tail -F ~/meetings/live/current.md                                   # 看即時筆記
tail -f "$ENGINE/app/state/autopilot.log"                            # 看助手在做什麼
launchctl kickstart -k gui/$(id -u)/com.meeting-copilot.autopilot    # 重啟助手
"$ENGINE/app/bin/copilot-known" Kubernetes TypeScript                # 這些名詞不用再解釋
"$ENGINE/app/bin/copilot-name" B 毛毛蟲                                # 指定講者 B 是誰（下次會議自動認出）
```
