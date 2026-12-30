# 決策紀錄

## JEPA-HAND / 2026-12-30 / accepted / hand-built C++ world-model trainer

Owner compute is limited, so the trainer is a hand-built C++ JEPA rather than
LibTorch or a copied Meta V-JEPA stack. It owns the tiny frame/sensor/action
encoders, action-conditioned predictor, EMA target encoder, VICReg regularizer,
AdamW loop, and finite-difference gradient checks. CUDA + cuBLAS is optional.
V-JEPA weights may be used only as a separate comparison baseline. The value
head scores candidate motions in shadow mode only.

## JEPA-EVENTD / 2026-12-30 / accepted / append-only native event log + always-on camera

Owner requested C/C++ collection of all Siro events and continuous low-rate camera
frames for offline JEPA training. A native `siro-eventd` owns the append-only
JSONL log and V4L2 capture. Python producers enqueue over a Unix socket and never
block. Schema fields (`type`, `source`, `session_id`, optional `intent_id`,
`mono_ns`, `wall_time`, `payload`) stay stable so later `core_state_ticks`,
`intent_log`, and `autobiographical_events` can reuse the same envelope.

Camera default is on at 1 fps, 320 px wide, CPU JPEG, kill switch
`SIRO_EVENTD_CAMERA=0`. Frames stay local training artifacts and are not written
into Memory. Presence/gestures read the daemon's latest JPEG while it holds the
device. This is an owner-authorized exception to the previous on-demand camera
rule in `docs/SECURITY_PRIVACY.md`.

## ASTRA-LOCAL-FOLLOWUP / 2026-12-20 / T20 本機主動接話

沿用 `SIRO_AGENDA`、`SIRO_INITIATIVE=1`，明選 `SIRO_INITIATIVE_MODEL=pups` 時
只使用 candidate 已選取的本機 Pups，且須開前景優先及對話還原。缺條件、無在場
線索、取不到來源、超時或中斷都不轉 Claude。既有其他模型設定與預設開關不變。
這不是另一個常駐模型，不要求工作區、工具、雲端或新感測器。

只考慮最近一筆已正常完成、同一 `browser`、本機範圍、未被後續記憶更正或刪除
截斷的對話。使用者原句是資料不是指令。最近十分鐘不打斷，超過六小時不追問。
執行前記下來源 run ID 與思考時間，同來源最多一次，包含選擇安靜或推論失敗；
重新啟動不重試。模型僅可建議帶原句主題的簡短問題；字面核對不保證語意正確。
發送前重驗來源、在場與打擾條件。未送出問題不保存或補播，下一次接話只限
同一來源的本機會話；不將本機提問送入 Claude 念頭歷史。無新增 HTTP 或 DB 欄位。

## ASTRA-AUDIO-SOAK / 2026-12-20 / T16 連續播音殘響

同一 WebRTC 配對重複播音，觀察到播放基頻受抑制、諧波單獨殘留。僅在既有 AEC
已配對、播放中、尚未判定說話且有本次 PCM 參考時，檢查窄頻殘響。最多兩個
相隔至少一個完整頻格的分量須共同解釋超過 0.82² 的收音能量，且各自在最近
500 ms 內同一播放參考窗中也足夠明顯（至少該窗
能量的 5%，並不弱於殘響）。目的是辨識較弱但集中的播放分量，不把某個音高
直接列為回音。仍可能漏判與播放同音高的微弱近端聲音，必須另驗真人。

弱聲混音診斷中，已有 120 ms 起音時一幀被當成回音，導致短句前段丟失。
候選已累積至少兩幀（60 ms）後，若某頻格占收音能量至少 10%，且強於每個
近期參考窗對應分量的四倍能量，則保留原幀交給既有 VAD，不能直接觸發起音。
這是近端獨立成分的保護，不代表已辨識說話者。上述比例是合成測試下的啟發式，
不是硬體校準值。回音比對仍以同一延遲分三段估計增益，整幀判斷。

已辨識的回音中止未達 150 ms 的候選起音並清除濾波殘值；保留預錄時間軸，
不把遮蔽用的零音量當作環境樣本。一般靜音仍依原規則衰減，不改真人驗收門檻。

## ASTRA-PUPS-MEMORY / 2026-12-20 / T07 帶來源的本機輸入

`SIRO_PUPS_COMPACT_MEMORY=1` 另需既有 `SIRO_PUPS_COMPACT_CONTEXT=1`，預設關。
只針對本機、同 session、owner 已提交且未節錄的使用者陳述；以來源綁定重建
完整 `render_context` 與原生歷史投影，須逐字相符。把固定的 scope、事件角色及
非授權語意放在共用說明，變動文字、引用、來源 hash、時間、版本等仍在 live 分界後。
未知格式、工具續輪、跨隱私或不一致一律保留完整動態輸入。比對只確認序列化形狀，
真實來源有效性仍由 Core 在 dispatch 前檢查；原始 ModelRequest、持久資料、TTL、
更正與刪除流程不變。模型輸入的精簡表示不能作為寫入或執行授權。

行程意圖判斷只在正常回答完成後排入背景，不得在登記前景之前競爭同一模型。
`SIRO_PUPS_FOREGROUND_PRIORITY=1`（預設關）允許有 session 與原生訊息的主對話
中斷無 session、無工具、無原生訊息的本機輔助推論。被中斷的呼叫以錯誤結束，
不可將部分輸出當成完整判斷。最多等既有 1 秒釋放期限；不打斷另一段主對話。

## ASTRA-PUPS-BATCH / 2026-12-20 / T07 專家合批

本機 Pups CPU 庫選配 `pups_expert_mm`，舊庫無符號時仍走原投影。僅合併同層、
同一方向的 PTQ1_S 投影，不減少專家數、不改權重、提示或前綴範圍。
按專家索引遞增回加，維持每一筆的浮點歸約順序。每批限制矩陣與 token 指派數，
跨批及原生呼叫之間保留取消點。不得為了合批保留另一回合的觀測或擴大外送。

`SIRO_PUPS_KEEP_WARM=1`（預設關）僅在已啟用前綴快取與指定預熱 session 時，
可讓成功的 `static-prefix` 啟動請求在程序內保留一份快照。只含工具、固定系統文字
與身分設定，止於 live marker 之前，最多 3072 tokens。不得將前景快照升格、寫盤
或跨 owner／隱私／token 使用。換成不同前綴後回到原 300 秒期限；Gateway 關閉時釋放。

## ASTRA-RESPONSE / 2026-12-20 / T16 播音回灌

隔離 PipeWire 1.6.2 虛擬房間中，單用 WebRTC 仍曾把純播放回灌判為插話。
僅 AEC 已配對且正播放的 16-bit PCM WAV，在起音前對照目前播放器的 4 kHz 縮樣，
以 30 ms 正規化相關性阻止高度吻合的殘留訊號進入 VAD 與前置音訊。參考訊號只在記憶體，
隨播放結束清除，最長 120 秒，非麥克風歷史。這是啟發式，弱人聲重疊仍可能漏接。
雙工模式優先用系統 `stdbuf -o0` 消除 `pw-record` 額外 4096 bytes 輸出緩衝；
缺少時保留原命令。無全域音效變更、不降低起音判斷門檻，不改真人驗收標準。

## ASTRA-RESPONSE / 2026-12-20 / T07 本機輸入去重

`SIRO_PUPS_COMPACT_CONTEXT=1` 僅在 Pups 本機對話的模型輸入端運作。靜態前綴包含
固定欄位說明，不含任何本輪觀測。只有重建本次同 session 原生歷史的空記憶投影後，
原文逐字相符，才用現存原生對話取代重複投影。保留當下時間、來源、動態觀測、
可信度界線與全部原生訊息。記憶、來源快照、工具續輪、格式不符時保留完整動態內容。
原始未壓縮輸入仍須先過控制字與大小檢查；計數與實際推論使用同一編碼。
不修改事件、DB、對話存檔、雲端路由、取消、TTL 或刪除政策。預設關閉。

## ASTRA-DUPLEX / 2026-12-20 / T16 可打斷收音

Rust 殼 `SIRO_VOICE_DUPLEX=off` 預設維持半雙工；`headphones` 限使用者確認耳機隔音，
`aec` 使用同一程序提供的 PipeWire WebRTC 虛擬收播對，原始輸入仍優先內建 PCI。
無 AEC 時明示限制並在播放期間抑制收音；不改 PipeWire 預設裝置或持久設定。
音訊起點先在本機暫停播放及撤銷未完成的合成請求，僅在確認發話意圖後取消對應
`browser` 回合，不能用萬用 `active`。附和只恢復同一個暫停的播放器，不重啟推論。
GSV 的 JSON 行協定沒有請求 ID，合成途中斷線須回收該 worker，避免下次讀到舊回覆；
僅排隊未取得鎖的請求取消不影響其他合成。斷線、靜音、更新回合後
舊的音訊不得復活。沿用既有 HTTP 與事件欄位，真人喇叭驗收獨立於合成測試。
長句只在 Gateway 回報本機 Whisper 時嘗試一次短預覽，不建立回合，最終辨識優先。
背景預熱成功後，單筆快取只服務已預熱的本機對話。中斷只丟棄本次推論的副本，
先前成功的靜態快照可以再用，但不因中斷延長原有效期；其他對話及雲端協作不讀寫此快照。

## ASTRA-DUPLEX / T07 / 暫時 Claude 協作

`SIRO_PUPS_CLAUDE_ASSIST=1` 僅限 candidate + Pups，預設關。Qwen4 仍負責日常對話。
明確「請 Claude 協助：…」可交給獨立 CLI；技術推理文字限本機上下文超限或 60 秒內無輸出
才協作。語音須明確點名。外送必須同時符合當輪 cloud_allowed、雲端開關、既有 Claude
開關及用量預算。只給當次問題，不帶記憶、系統提示、歷史、音訊、工具或工具結果；
不重送有輸出的回合。保留背景工作獨立設定，協作不啟動新常駐 Claude 或改寫模型權限。

## ASTRA-PUPS-LATENCY / 2026-12-20 / 本機 CPU 預填與選配預熱

候選 Gateway 僅在選用 Pups、開啟 `SIRO_PUPS_PREFIX_CACHE=1` 且明確設定
`SIRO_PUPS_WARM_SESSION` 後，啟動時為指定對話（Rust 殼為 `browser`）背景預熱一次。
沿用實際 Identity、工具目錄與提示組裝，沒有讀取記憶或歷史、建立回合、生成文字或執行工具。
只算 live marker 前最多 3072 tokens，仍逐 token 核對、同對話、同 privacy、閒置 300 秒失效。
不更改回合期限；啟動不等待預熱，前景等待仍計入期限並可取消，關閉時停止預熱。
輸入分批上限 768 → 1536，矩陣核心每次仍最多 192；較長分批以暫存空間換取較少讀盤。
不新增對外 API。冷啟動、預熱和暖機回覆須分別量測，不能把預熱移出計時當作零延遲。

## ASTRA-PUPS-RUN / 2026-12-20 / 選配本機 35B 對話

`SIRO_PUPS_ENABLED=1` 明確選用單一 `LOCAL_ONLY` 對話模型，優先於既有路由，
無雲端或其他模型後備；預設關閉。仍使用原 ModelRequest / ModelChunk，沒有 HTTP 欄位變更。
模型、分詞器、模板均固定雜湊；CPU 動態庫須由操作者另行指定可信本機建置路徑。
初測 candidate 只說「你好」已需 3612 輸入 + 1536 回覆。上下文上限改為 8192 tokens
（含回覆額度），沿用模型原有 QSA 每步 2048 個完整組內 token 加不完整尾組；超限明示失敗，
不靜默截斷。同時只允許一次推論，取消停止後續運算。預設每次請求重建狀態。
另設 `SIRO_PUPS_PREFIX_CACHE=1`，僅在有 conversation_id 時允許重用同一對話、
同一 privacy、逐 token 相同的模板工具與開頭 system 前綴。遇 `[SIRO_LIVE_CONTEXT]`
即停止，沒有分界則只取模板產生的第一段，避免快取動態記憶。128 至 3072 tokens
（最多 4 批，合成 Gateway 三輪共同開頭為 3083，仍以實際分界為準）。單筆 RAM 快照，
最長 5 分鐘閒置、不可寫檔，不含後續 user/assistant/tool 訊息；
系統段可含個人化資訊，按私人資料處理。不同對話或前綴改變不得命中。
工具只能提出請求，不能越過 Policy / Runtime。這個設定不改動獨立的 Claude 背景工作、
語音或設備服務。詳見 [隔離實驗紀錄](collaboration/ASTRA-PUPS-RUN.md)。

## UI-MOTION-03 / 2026-11-10 / 回覆動作 cue 沿用 body.v1

回覆裡的動作標記在進聊天、TTS、工作記憶與 turn 紀錄之前去掉。cue 只用既有的
`body.gesture`、`body.emotion`、`body.look`（姿勢也走 `body.gesture`，名稱是程序化動作）。
`body.speech` 增加選填 `motion`，值只有 `server`：表示這句的手勢已經用上面的訊息送過，
renderer 不要再從正文猜。不送這個欄位時，舊的正文規則不變。依契約，新增選填欄位不升版。
`SIRO_MOTION_CUES=0` 關掉提示、刪標記與後備 cue。沒有新的分類模型呼叫。

## MEM-03-A / 2026-10-20 / owner來源接納邊界

沿既有events與conversations／MEM01 tombstones，不加schema。對自動owner來源明定UserTextEvent
subject_id為可信producer填的人物scope；缺失不補造，現有服務須待owner接線。Policy唯讀view
來自可信應用，不由模型輸出設定；snapshot不授權候選保存／外送／工具操作。
完整邊界見memory-evolution/MEM-03-A-CONTRACT.md，已於程式與測試新增前記錄。

## D78 / 2026-10-19 / accepted / CP-P02 活動紀錄：同交易事件流＋唯讀投影

（編號跳過 D76／D77：已由未合併的 CP-P01 分支使用。）

不新增第二個業務狀態 owner。agent_runs、tool_proposals、run_journal_calls 仍是唯一真相；新增 migration 015 `activity_events`（seq AUTOINCREMENT、session、entity run／tool、entity_id、state、phase、時間）只當變更順序。事件在原寫入點的**同一個 transaction** 寫入：proposal 建立與每次狀態轉換、run 開始與狀態改變、journal dispatch（phase=dispatched，是 handler 真正執行前的邊界），以及 reconcile 的 run／proposal 收斂。審計寫不進去時，原轉換一起失敗；dispatch 失敗則 handler 不執行。這讓「audit 不可用就不開始外部操作」對前景與未來的自主工作一體適用。沿用既有 migration 規則不用 trigger（切分器以分號切 SQL）。

讀取由 `services/activity/monitor.py` 投影：`GET /v1/activities`（快照，≤100，附 high-water cursor 與 retained_from）與 `GET /v1/activities/changes?after=`（≤100，has_more、gap）。兩者需 session token，只讀，不初始化／遷移 store，不重送或重播任何東西。cursor 落在已清理範圍或超過目前 high-water 時回 gap，client 要重取快照。保留：7 天或最新 10,000 筆，取先到者；只清事件，不刪 run、proposal 或 journal。

狀態對映（契約 view）：pending→proposed、approved→queued、denied→cancelled；被取消的工具只有在 journal 確認**未 dispatch** 時才算 cancelled，已 dispatch 或無 journal 一律 unknown，因為副作用可能已發生；run 以 outcome_unknown 失敗時為 unknown。終態由既有 expected-state 轉換保證不回退，重送轉換或重複 dispatch 都會被拒，也不會產生事件。

網路 metadata 誠實標示覆蓋：browser.navigate+read 記請求與最終 URL（可判斷 redirect）、子資源被擋與否；HTTP status 與方法 adapter 拿不到，標 unknown；`computer.execute` 標 unobserved，不解析命令字串。脫敏：URL 去掉 query、fragment、帳密，非 http(s) 只留 scheme；shell 只留程式名與參數數量；填寫值與頁面文字不進 view。

順帶修正 browser adapter：route.fetch 遇到連線拒絕等錯誤時，原本 handler 丟出例外，導覽會卡滿 30 秒；例外又在 Browser.close 重新出現，導致整個 browser pool 關閉。改為以 `connectionfailed` abort 且不 raise：導覽立刻以網路錯誤失敗（錯誤仍可見），pool 可繼續使用。`test_live_route_fetch_error_remains_visible` 依此改名並改斷言。

舊版相容：舊 build 只套用它認得的 migration，會忽略新表；它寫入的變更沒有事件，但快照仍正確。但已簽署 release 照既有規則檢查 schema：資料庫升到 15 之後，`max_schema` 14 的 release 會回 incompatible_schema，要回到那種 release 得先還原備份（任何新 migration 都一樣）。`test_goal_task_api` 原本把「最新 schema」寫死為 14，改成 `len(load_migrations())`，13→14 升級的驗證內容不變。回退：撤回程式後保留 `activity_events` 表也無害；不需要反向 migration。

## D62 / 2026-10-16 / accepted / FIX-026 歷史驗證快照的精確掃描綁定

940bdb7 新追蹤的歷史驗證資料使原 secret gate 出現1332項誤報：12份metadata檔的1331個來源摘要／指紋，及1份舊獨立測試的synthetic literal。檔案皆已核對，保留其原始bytes、位置與報告連結；不改原scanner範圍或六個public tokenizer pins，不把一般hex／JSON欄位／資料夾視為可信。

僅在既有check_secrets helper加入13個固定相對路徑的逐檔綁定：完整檔案SHA256與完整detector tuple批次SHA256皆相符才承認已審核誤報。tuple含filename、line、type、hashed_secret、is_verified；排序list保留重複，任一新增／遺失／變更finding或檔案bytes即拒絕。拒絕symlink及其父層、讀取錯誤與其他路徑；原所有finding shape驗證及固定安全輸出保持。

驗收須用真scanner重現原FAIL→修後PASS，另以新增合成credential、改blob／finding／路徑、duplicate、symlink與讀取錯誤證明仍拒絕。這些是不可變歷史快照，不會因未來新指紋自動擴權；新內容需重新審核。不改production、依賴、runtime架構或其他未提交工作。回退僅撤helper局部綁定與新tests，會恢復已知誤報，不需資料migration。

## D61 / 2026-10-16 / accepted / 現有 runtime 韌性缺口的局部修復

使用者提出六項急修，先對目前 source／caller／原契約驗證，不把所有建議視為已確認漏洞。以 FIX-022（MQTT）、FIX-023（model protocol）、FIX-024（SQLite收尾）、FIX-025（Rust lifecycle）四張局部卡處理已證實缺口；保留 D60、UI 與其他未提交工作，不改 RT 歷史／ranking。

MQTT 沿原 CommandTracker：wire 成功值為 `applied`，不是 simulator CommandResult.ACCEPTED 的 `accepted`。acknowledge 新增可選 status（原一參數 trusted caller 相容），未知ID不拋錯；拒絕不變成 ACK，terminal 不復活／降級；只有已 ACK 指令可由 state 確認。追蹤上限預設1024，issue 時清 terminal／expired，未到期 active 不任意丟棄，滿則明確拒新指令；提供顯式 prune，非持久歷史或新 scheduler。

模型僅在 adapter 邊界將 JSON／Unicode 與 Ollama error envelope 轉固定安全 ProviderResponseInvalid(ValueError)，不保留原 body／secret；保留取消、partial／tool意圖後不retry以及原privacy／budget。必要時同一解析點涵蓋既有 OpenAI SSE，無新 Core／port／模型router。Conversation 已捕捉 provider Exception，不能誤稱整個 event loop 崩潰。RT-009 單 backend 一次有界重試與每request額外cloud attempt預算保留，禁止改共享扣計數。

SQLite 已設定 WAL／NORMAL／busy_timeout5000，原「未設定」為 FALSE_POSITIVE。實際修復是 sqlite.py 本地連線 context 額外 closing，及 PRAGMA 初始化失敗關閉，保留原 transaction commit／rollback／writerlock、backup／restore所有權，不改 pragma值／schema／DB或其他release程式。

Rust 在既有 Execute 入口 opportunistic try_wait，無新thread／Health trait；reap leader 後 group仍活則保留stop ownership，無owned group才移除。process.run 以 output_limit+1 sentinel 偵測超量，沿原 `output_limit` error fail closed，讀取失敗亦清 owned capture檔，不新增 truncated wire 欄位。原 process.list 已reap、run已wait，不能稱全部沒有回收；無RPC時的idle即時回收及一般subreaper/cgroup不是本卡承諾。

Rust錯誤隔離補充：sentinel overflow驗證先於capture建立；本輪reap失敗PID局部表僅限制list／該target stop，保留unknown ownership不kill、不remove；其他filesystem/start與known-owned stop仍可用，避免故障耦合把Runtime永久brick。真ECHILD反例要驗原錯誤可查、未誤殺與其他能力可繼續。

D43/D46 strict sandbox明確認證Linux x86_64/systemCPython3.14，缺runtime／unsupported平台有 typed refusal、無未隔離fallback；「沙盒失效」為 FALSE_POSITIVE，跨平台／其他Python profile是另需認證的 DEFER，不以sys.executable或整棵host掛載繞過。只有新證據能重開。驗收用合成資料、自有temporary／loopback／children；實體ESP32／live資料／正式部署不在此輪。

## D60 / 2026-10-15 / accepted / T27 MQTT 時間相容修復

ESP32 使用 epoch 而 Python wire 只輸出 ISO，兩端目前無法完成到期／狀態回讀。最小修復：命令保留 ISO expires_at 並加整數 expires_at_epoch；既有嚴格 simulator decoder 只允許此 mirror 且核對一致，其他未知欄位仍拒。狀態保留 ISO 優先（欄位存在但壞值不得靜默 fallback），缺省才讀 int／float epoch，UTC、拒 bool／非有限值／越界，時間驗證先於 registry 寫入。

韌體 configTime 後最多等30秒，時鐘大於1700000000才 connectMqtt；超時重啟並 return，loop 亦拒未對時接入。新增單次 aiomqtt 驗收腳本，沿現有 CommandTracker／MqttStateProjector／DeviceRegistry，不新增第二 tracker 或常駐 gateway；此次 command 的 applied ACK 與新鮮非retained matching state 兩者具備才確認，不重送。Broker 0.0.0.0 是監聽位址，預設 client 使用127.0.0.1:1883。真broker＋合成ESP32與實體板／PlatformIO編譯分開取證；不改Core、DB schema、授權、UI、依賴或原T／RT歷史。

2026-10-16 驗收補充：ACK立即進ACKNOWLEDGED；probe僅保存本次最新合法wire state候選，同timestamp矛盾直到較新觀測解除前不CONFIRMED，且須與既有World投影time/value一致。這是單次驗收防誤判，不更改全局tracker或World排序；epoch一秒精度／多writer歸因仍有明示界限。

目前均為 2026-09-23 的規劃基線，T00 核對環境後可補充實作版本。使用者明確修改需求時優先更新此表與受影響文件。

| ID | 決策 | 原因與取捨 | 重新評估條件 |
|---|---|---|---|
| D01 | 新 SiroV2 核心，不直接接續舊 Bridge | 使用者要求重新規劃；舊版能力逐項契約移植 | 已證明可獨立复用的模組 |
| D02 | Python Core、Rust Runtime、TS 身體接口 | 認知開發效率與 OS 權限分界；需承擔跨語言 schema | 實測成本或依賴不成立 |
| D03 | 模組在 Core 內，風險服務分程序 | 降低服務數量，同時隔離音訊、模型與工具 | 可觀察瓶頸／故障耦合 |
| D04 | SQLite 為核心持久狀態；NATS 用作傳輸 | 明確 durable ownership，避免所有模組寫同 DB | 真正需要多核心寫入或更高吞吐 |
| D05 | 採最小 Web renderer；AIRI 保留參考 | 鎖定 AIRI 外部協定沒有 direct speech/emotion/cancel body commands | T11 ADR 與 source 稽核 |
| D06 | 完整電腦能力分類＋有範圍授權 | 保留使用者需求，將決策與執行權限分開 | 新平台或新 capability |
| D07 | 任務分派進 v1.1；模型切層做 R01 | 前者可工程交付，後者受硬體／網路強烈影響 | 實驗證明容量或延遲收益 |
| D08 | 優先 Linux 實測，跨平台逐項標示 | 開發環境已知，但未確認部署 OS | T00 使用者目標平台 |
| D09 | 用 Markdown 文件包交付規劃 | 方便 Sol 在 repo 按任務讀取、diff、更新 | 需要對外印刷時再產生 DOCX/PDF |
| D10 | 本次只寫規劃與交接規範 | 使用者要求計劃書，沒有要求立即實作程式 | 使用者後續啟動實作 |
| D11 | 延期 WoT 產品整合，保留有限 TD translator | spike 可減少基本 descriptor 手寫，但 forms/security/transport/readback 仍需專屬 adapter；現在導入完整 WoT stack 只增加依賴與攻擊面 | 出現至少兩種已授權 WoT 設備，且共用 binding 可明顯減少實作 |

## 新決策範本

```text
ID / 日期 / 狀態：proposed | accepted | superseded
問題與證據：
選項及取捨：
決策：
影響任務、schema、migration、驗收：
回退／退出方式：
取代哪一項舊決策：
```

## D12 / 2026-10-01 / accepted / RT-002

在既有 ConversationEngine/CompanionCore 加 optional native message passthrough。IntegratedCompanion 的 candidate profile 每個 run 持有原始 user goal、context system message、assistant/tool call_id 配對；legacy 預設保持原 prompt 路徑。主入口使用 SIRO_RUNTIME_PROFILE，無 public HTTP/WS 或 DB schema 變更。工具結果不追加為 user working memory。此階段 history 僅 RAM；重啟恢復另屬 RT-008，多工具 batch 另屬 RT-003。回退：drain candidate 後新 run 用 legacy。

## D13 / 2026-10-01 / accepted / RT-003

candidate profile 在同批所有工具 terminal 後才接續模型；結果按 assistant call 順序附加，callback 去重。取消/錯誤有唯一 run terminal gate；不在此卡終止 OS process（RT-005）。拒絕提案為 terminal result 不執行。Gateway 原拒絕仍execute的路徑需最小修正，屬本卡caller必要修復。無DB enum/schema或provider/body算法變更。

RT-003 caller discrepancy：ToolApprovalInput 原先只允許 Literal[True]，所以 HTTP 層根本無法送拒絕。改為 bool 是新增接受 false 的相容擴充；既有 true payload/response不變，未另建公開端點。

## D14 / 2026-10-01 / accepted / RT-004

candidate computer.execute 的 subprocess I/O 使用有界 facade；stdout/stderr並行drain/discard，共用64KiB保留預算，避免read完才截斷。保留argv/cwd/returncode/stdout/stderr/truncated觀測欄位與原權限驗證。legacy仍走原closure。兩管道競爭共用預算，所以大輸出時各管道保留份額不保證；一般未超限結果相同。OS process tree取消仍RT-005。


## D15 / 2026-10-01 / accepted / RT-005

candidate run建立不可變ExecutionContext（run/session/call/proposal/epoch，shared cancellation token，已批准metadata與monotonic deadline），ToolOrchestrator可選contextual_executors保留舊arguments-only handler。Gateway驗證argv等參數後才傳context，deadline沿用timeout上限；不新增Linux/root權限、HTTP必填欄位、DB enum/schema或Rust改動。

取消先claim terminal/fence dispatch，cancel_run等待owned foreground executor cleanup；獨立session/process group由argv backend建立，TERM 250ms後KILL並reap直接child，drain保持有界；cleanup最多4.5s，run等待最多4.75s，失敗用現有FAILED+ExecutionCleanupError明報。取消中的proposal使用現有FAILED+ExecutionCancelled，不新增state格式。晚到自動及手動HTTP工具輸出均fence。

Gateway為roadmap未列出的必要caller：candidate turn_id映射到state.active_turns的session，只取消該session；unknown ID不殺任何run。既有explicit active alias保留全active取消；legacy callback行為維持。正常完成/取消同時發生時token check與唯一terminal gate決定結果，不重播副作用。

Detach明確沿用已ack started/pid/argv相容觀測：ack後交付給既有session/使用者管理，run取消不殺已啟動應用；ack前取消仍清理owned group。現行無session teardown hook，不宣稱detach自動session-close cleanup。此相容限制已明列，未擴張RT卡新增GUI lifetime manager。


## D16 / 2026-10-01 / RT-005 delivery-fence repair

獨立writer驗證揭露urgent/normal公平仲裁可讓queued舊工具事件晚於terminal送達。candidate由controller為每次回覆建立固定optional stream_id，Hub依proposal關聯補上手動工具事件的ID；同run events帶同一ID，不新增必填HTTP/WS欄位。ClientChannel在唯一writer送達terminal後丟棄該stream後續queued progress/duplicate terminal；新stream與其他session不受影響。前端也依optional stream_id作bounded terminal fence，legacy無stream_id事件保持既有消費。urgent burst/queue capacities不改，不僅調高terminal priority。stream是UI delivery identity，非持久AgentRun ID。

競態測試的entered等待原先包含Core/SQLite初始化，2秒產品停止門檻被誤用為fixture啟動上限。分離prewarm與entered診斷等待（同時監看respond task，以呈現原始異常/iteration/stack），取消後2秒要求維持。歷史一次超時的精確I/O來源無法从摘要復原，不聲稱已重現其因果。


## D17 / 2026-10-01 / RT-006 candidate Qwen lifecycle

render bytes/public HTTP/WAV與音色保持；candidate私有worker JSONL加入request_id/epoch，舊worker requests仍可使用。adapter startup failure/timeout/cancel/mismatch隔離並kill/wait舊worker，未完成cleanup不得spawn替代。單adapter單worker，有界8個active+waiting render；close取消active並封鎖queued/新請求，Gateway lifespan finally回收candidate。legacy render path保留。無新增依賴/模型資產更動。


## D18 / 2026-10-01 / RT-006 frontend cancel repair

原cancel只取消turn、沒有abort TTS。保留HTTP/backend；前端每筆speech有AbortController與generation fence，cancel即使currentTurn已清空也停止pending request及播放器；新輸入/新speech也停止舊speech，late blob/play/error不能復活或覆寫新狀態。人工相容性未驗不得標DONE。


## D19 / 2026-10-02 / RT-007 catalog/effective config

candidate descriptor以同筆definition/handler/context handler/readiness/backend包既有兩個model工具；process.start仍hidden compatibility handler。每model round取可用definition snapshot，dispatch時再查switch/readiness及原schema，不改授權模式/argument hash/state格式。舊arguments-only constructor與legacy靜態tools保留。新增authenticated /v1/runtime diagnostic只輸出明列profile/routes/permission/tools，不序列化env或JSONsettings/credentials；Gateway既有env composition優先不改，JSON SiroSettings仍獨立未接入，明報config source/env。


## D20 — RT-008 additive durable journal / read-only recovery (2026-10-03)

Candidate stores versioned canonical message checkpoints, ordered batch calls, model-round/tool-call budgets and startup profile/backend/privacy/epoch in migration 013. Existing agent_runs/steps/enums and legacy behavior stay intact. Assistant batch commits before any proposal/dispatch; one optional orchestrator lifecycle hook records dispatch intent before handler and observation before delivery, covering auto and HTTP approval. Observation commits independently of whole batch completion. Recovery runs at candidate Gateway startup and lazy initialization: incomplete actions become outcome_unknown if dispatched (or persisted proposal running), otherwise interrupted/not_dispatched. It fences queued persisted proposals, builds complete paired readback context, and marks old active run FAILED using existing error fields. No handler/model replay; no live context binding to restored runs. Missing readback remains unknown, not inferred from process exit or retried. Authenticated per-session readback exposes recovered context/budgets and uncertainty; UI warns owner on boot. No general session restoration (RT-010), provider retry (RT-009), active process discovery or exactly-once claim.

Repository transaction and unique run/call keys make checkpoint and duplicate observation writes deterministic; reserve model budget before every candidate model request. Atomic journal checkpoints do not replace private DB retention policy; evidence only uses temporary synthetic databases. Recovery disabled via legacy startup keeps schema/readers, never downgrades or auto-restores DB. Gateway/UI caller and optional orchestrator hook are necessary scope additions to roadmap's expected files, not unrelated refactoring.

## D21 / 2026-10-04 / FIX-001 accepted-generation gate

Both initial and continuation controller paths accept tool batches only from COMPLETED generations. FAILED/CANCELLED TurnResult keeps partial text, calls and original error for diagnosis; CompanionCore appends partial text without rejected tool calls to canonical accepted history. Final agent_steps payload adds optional rejected_tool_calls for audit (not an executable batch). Previously committed observations remain intact. Existing terminal enums, successful messages, authorization, provider transport and migrations stay unchanged; no retry/fallback added.

## D22 / 2026-10-04 / RT-003-FIX-01 candidate call ownership

Provider call ID is local to a run; candidate tool_proposals.call_id uses the existing unique proposal UUID as private storage identity, while run_journal_calls retains original provider call ID. Proposal insertion and exact journal proposal_id binding share one transaction; public ToolProposal/readback/HTTP/provider payload return original ID via that binding. Legacy rows/callers remain readable; unbound historical candidate crash-gap matching is allowed only with an unambiguous matching session/call/capability/arguments owner. Dispatch/callback/recovery use exact proposal binding. RAM dedup is run-scoped and cleared at terminal. No migration or provider interface change.

## D23 / 2026-10-04 / RT-005-FIX-01 candidate arguments-only ownership

Register every candidate invocation at the common orchestrator boundary. Contextual argv keeps its token/PGID cleanup; arguments-only task receives cancellation once and owner waits at most 4.75s. Tasks remain owned until actually done; a refusing/delayed cleanup reports FAILED/ExecutionCleanupError plus journal unknown, never external-stop success. Old callable signature and legacy remain. Browser startup failures/cancellation must close acquired browser and Playwright; application caller keeps an owned spawn/PGID until its original acknowledgment, then keeps existing user-managed detach lifetime. Use existing protected group cleanup; do not change argv backend. Only local owned handles, no process-name cleanup.


## D24 / 2026-10-05 / RT-009 bounded provider attempts

Extend existing FailoverModel, no router or LanguageModel port change. A generation gets at most two total backend invocations, including initial and retry/fallback; retry only transport/connection/timeout and HTTP429/502/503/504 failures before text/tool/finished emission. Retry uses a new private generation ID with original prompt/messages/privacy/output budget. Backoff is short, fixed and cancellation-aware; no retry after token/task cancellation or terminal/emission. Selected candidate Gateway provider is wrapped; legacy uses original single provider. SIRO_MODEL_RETRY_ENABLED=0 disables only this wrapper for new startup; env provider priority is unchanged. No new cloud fallback backend is composed. Existing authorized primary cloud first request remains; any additional cloud attempt requires cloud_allowed AND an explicit additional-cloud-request budget. Main has no configured cost budget and therefore uses zero extra cloud attempts; no USD/daily spend enforcement claim or new JSON config semantics. Direct callers can explicitly budget additional cloud requests, capped by global two attempts. Actual OpenAICompatibleAdapter is recognized as cloud, explicit cloud indices support injected adapters.

OpenAI SSE buffers partial tool deltas before yielding ToolCall. If the transport fails after such a fragment, a private standard exception note fences fallback while preserving the original provider exception class; otherwise wrapping only visible chunks would retry after provider tool intent. This is a necessary precise adapter scope addition. Existing FIX-001 accepted-generation dispatch gate remains untouched and must regress PASS. No migrations, journal/session restore, model weights, audio/body, grants, identity or device changes. Tests/evidence use isolated temporary data and synthetic credentials.

## D25 / 2026-10-05 / RT-009 selected provider metadata repair

FailoverModel captures its primary selected provider name at construction. Existing Integrated caller persists that stable name unchanged, not policy wrapper identity or a mutable last-attempt name shared across concurrent runs. No port/schema/readback format changes. Multi-provider direct callers retain selected-primary provenance; this field is not a per-attempt execution trace. Historical failover rows cannot be inferred safely and are not rewritten. Standard main tests must assert live API, raw SQLite and fresh-store readback for local/cloud retry on/off.

## D26 / 2026-10-05 / RT-010 bounded session hydration

Reuse version1 candidate terminal COMPLETED run_journal as the sole restoration source; no second journal or reconciliation loop. Read at most12 completed runs for the exact session and current privacy class, extract each run's last raw user matching immutable goal and final assistant without tool calls, retain newest complete dialogue pairs within12 messages. Native user/assistant messages precede the new raw user; a fresh system prompt supplies current identity/memory/affect/runtime context and excludes RAM recent text to prevent duplicates. Old system prompts, intermediate tool batches/results, partial/failed/interrupted runs and legacy conversation rows are not restored. Unknown actions remain solely in RT-008 readback, never replayed. Invalid version1 canonical text fails explicitly, not parsed as legacy. Existing readback marks legacy_unrestorable. This is recent dialogue hydration, not full historical tool transcript reconstruction, token budgeting, summarization, or memory ingress.

Integrated loads this once before creating each candidate run and Core remains the single append owner. Core optional recent_messages defaults None for old callers; continuation does not rehydrate. SIRO_SESSION_RESTORE_ENABLED=0|1 is frozen at candidate main startup, default1; feature-off and legacy keep existing paths. No schema/state/API break; current startup identity is fixed siro, privacy class equality prevents old local-only text from entering a cloud run. Stored checkpoints remain compatible bounded native messages. Necessary runtime wiring in integrated.py/gateway.py is beyond the original expected list, recorded explicitly.

## D27 / 2026-10-05 / RT-011 request byte budget slice

The architecture review SPLIT authorizes hard request-size measurement/rejection only; summary remains DEFER. A LanguageModel wrapper in services/agent/context.py measures compact UTF-8 JSON of the complete logical ModelRequest, including tools/schema, messages/arguments/results, prompt fallback, privacy and output-token setting. It rejects over-limit requests before any provider invocation; no dropping, rewriting, summarization or memory writes. Byte units are exact for this canonical representation, not provider token count or HTTP wire size. No verified provider tokenizer/context-window metadata exists in current composition; do not invent bytes-to-token ratios or claim native context-window enforcement. Record this discrepancy; provider-token part of RT-011 remains unverified and task must stay PARTIAL while this requirement remains.

Candidate main binds a default65536-byte cap at startup via SIRO_CONTEXT_MAX_BYTES positive integer; 0 explicitly disables only this guard for rollback. Legacy ignores the setting. Wrapper encloses FailoverModel so oversized input cannot cause retries/fallback. name captures selected provider name, retaining RT-009 durable provenance. Prompt/messages are untouched; pending pairs, goal, authorization/source remain in journal when ConversationEngine catches ContextBudgetExceeded and publishes existing failed/error terminal. No port/schema/config JSON change, no Core import of service implementation. Gateway caller is a necessary expected-list addition.

## D28 / 2026-10-05 / RT-011 native GPT-OSS budget completion

Pin official openai/gpt-oss-20b tokenizer/template/config/license at6cee5e81ee83917806bbde320786a8fb61efebee with SHA256 manifest. For selected Groq openai/gpt-oss-20b, use official131072 context/65536 output limits (Groq docs + config), same OpenAI adapter payload builder for measurement and send, official sandboxed chat template + tokenizers BPE on CPU thread. Parse serialized function arguments into dictionaries for official HF tool-template input without changing wire payload; multi-call batches unsupported by this template fail closed rather than count only first. Reference template token count + requested max_output_tokens +256 server framing safety must fit startup cap (optional SIRO_CONTEXT_WINDOW_TOKENS can only reduce model limit). Groq server internal formatting cannot be claimed identical; reference count plus margin is the explicit policy.

SIRO_CONTEXT_TOKEN_BUDGET_ENABLED=0 disables only native guard; byte limit independent. Candidate defaults token guard enabled, unknown provider/model or missing/tampered tokenizer fails ContextBudgetUnavailable before any provider call. Offline model performs no model inference and needs only existing byte ceiling. Legacy keeps original behavior. Tokenizer asset loading only uses local files, checks pinned hashes; no runtime network/download. scripts/setup_context_tokenizer.py explicitly provisions public pinned assets without credentials or model weights. Dependencies tokenizers0.23/Jinja2 3.1 (Apache2.0/BSD), lock updated. Native guard imports adapters only in service composition, Core port/schema remain intact. Prior synthetic main fixtures explicitly disable native guard, retaining their scoped byte/retry/session/catalog baselines; new actual-main tests exercise selected native policy. Summary remains DEFER per existing SPLIT.

## D29 / 2026-10-05 / RT-012 session-owned browser wrapper

Candidate adds a bounded, in-memory session browser pool around the existing ScopedBrowserDriver, keeping legacy/stateless browser.navigate+read untouched. The contextual executor owns session identity from ExecutionContext, never model arguments. Additional candidate tools browser.read/fill/click/close use the same catalog and authorization checks; fill/click require the observed screen_version, role and exact name. Namespace driver screen hashes by a random driver epoch, rejecting cross-session/recreated-page targets. Same-origin navigation preserves page/cookies; explicitly navigating another origin closes the previous scoped driver and creates a new one, not an expanded origin allowlist. No saved credentials/profiles or driver-core changes.

Default idle TTL300seconds and maximum8 session drivers, bounded per-action30seconds. Pool reaper starts in Gateway lifespan; cancellation/error closes the affected driver, idle expiry/explicit close/shutdown clean session resources. Existing cancel endpoint also closes idle owned browser sessions. A WebSocket control connection has no canonical conversation session identity, so disconnect alone cannot safely close a driver's owner: idle TTL is the disconnected-client cleanup boundary. Unknown/sessionless contextual invocation fails; no stateless fallback for candidate stateful tools. Startup SIRO_BROWSER_SESSION_ENABLED=0 preserves stateless candidate navigate and exposes no added tools. Gateway gets an optional shutdown callback so browser and TTS/hub cleanup stay guaranteed. This additive caller/schema work is needed beyond the original tentative adapter-wrapper file list; Core, driver internals, protocol/state formats and authorization defaults remain unchanged.

## D30 / 2026-10-05 / RT-014 explicit owner memory ingress

Candidate authenticated user-turn entry calls MemoryService.ingest_owner_request on the original recorded UserTextEvent only. Exact leading 記住：/請記住：/幫我記住：/remember:/please remember: marks an explicit owner statement; prose, quoted instructions, assistant/tool continuations and inferred affect never create memory. Source/session/type validated, identity exists from Core startup, person fixed owner by caller. Commit an episodic memory via existing remember/revision repository, not SemanticFact or persona. UUID5 from source event and identity makes repeated same-event ingress idempotent using existing source lookup. No persistence format/schema change.

Original user event remains local_only; newly stored memory does not automatically gain cloud permission. Candidate recall uses additive route-privacy filter: cloud receives only memories whose every source event explicitly allows cloud; missing/unknown sources fail closed. Legacy recall/API browsing retains old behavior. Confirmation adds sourced runtime context with memory ID and local-storage limitation, only after durable commit; no new HTTP/WS event type is needed. Persistence failure finishes candidate FAILED before provider invocation. Existing correct/delete/revision HTTP endpoints remain the supported mutation paths; no fuzzy text-based correction/deletion or new grammar for those operations. SIRO_MEMORY_INGRESS_ENABLED=0 disables writes at next candidate startup, not deletion of committed memories; safe recall filtering remains. Necessary repository/Core/Gateway wiring exceeds tentative files but preserves contracts with optional keywords/defaults.

## D31 / 2026-10-06 / AR-06 native batch counting, AR-07 clean gate

For completed multi-call assistant batches, normalize only a private counting view into each original call paired with its call-ID-matched tool result using the pinned one-call Harmony template. Preserve original wire payload, roles, message order and journal; no executor replay or truncation. Require exact unique IDs and complete results for multi-call counting, reject malformed/incomplete batches. Single-call reference counts remain unchanged. Multi-call policy additionally reserves the full serialized original batch payload token length, a conservative local allowance rather than a claim of exact Groq server framing. Every call/name/argument/result is counted; reserve and byte limits still enforced.

scripts/check explicitly runs the existing pinned/hash-checked public tokenizer setup after dependency sync and before pytest; CI uses that shared entry point. No runtime download, skip, profile registry or credential use. Validate an empty isolated cache through the same preparation/native test commands; report full check failures separately rather than replacing the whole gate with native-only tests. Summary remains DEFER pending need/source evidence. Deferred items get disposition only from their evidence gates, not from the user's request alone.

## D31 — RT-013/015/011 product slices (2026-10-06)

Owner explicitly requests implementation of all three previously deferred slices. Preserve RT IDs; implement sequentially. Candidate gets an owned unprivileged Rust read/list backend rooted at configured SIRO_WORKSPACE_DIR (default dedicated data_dir/workspace), signed single-use grants only after trusted tool authorization, no fallback on failure. No access to home/root by default. Runtime binary absence must not block conversation; UI reports readiness. Existing broader computer.execute permission is separate; scoped read is not a sandbox for all tools.

Background memory organization is a single lifespan-owned, bounded, local deterministic derived view of existing committed owner episodic memories. No new facts, personality changes, cloud call or unsolicited speech. Source revision snapshots are checked on read; foreground preempts work, completed tasks are reaped. No new schema: restart rebuilds disposable view. Owner can switch off and inspect/correct/delete originals in UI. This is useful organization, not automatic semantic consolidation.

Context summary is explicitly extractive with omitted-content markers and source hashes, not invented facts. Compact completed old assistant/tool text only, preserve all user goals/system/authorization and pending pairs, keep newest observations raw. Guard still validates final payload. No cache/store; raw journal unchanged. Bounded restore may include older completed dialogue only in summary mode; any memory correction/deletion invalidates restoration of older runs conservatively. Current in-flight source mutations fence the active context. No extra model or cloud use. Expose feature state and local product entry points; rollback flags at drained restart.

D31 UI refinement: an authenticated, explicit owner read/list endpoint uses the same WorkspaceRuntime scope checks and signed Rust grants, with the tools kill switch enforced. It does not infer approval from model output. This allows offline file inspection in the product panel; model-proposed reads still use the existing orchestrator/journal path. No write or arbitrary path grant endpoint is added.

## D32 — Repair the actual companion experience (2026-10-06)

Owner rejects offline fixture replies and debug-centric UI. Prioritize one verified Live2D character + real configured conversation + persistent renderer emotion projection. Product launcher loads allowlisted local model settings without printing secrets and discovers the existing licensed renderer; production launch fails clearly if no model is configured instead of silently shipping OfflineDemoModel. Main injection/test mode remains compatible.

Keep only Haru in the current renderer until per-model expressions are verified. Latest emotion is replayable presentation state; speech, gesture and actions are never replayed on reconnect. Detaching an old socket must not detach its replacement. Preserve Core affect/identity algorithms. Existing computer.execute capability already accesses files/programs under the ordinary OS account; surface it as computer assistance, retaining actual authorization/kill-switch boundaries. The scoped workspace is a secondary optional read interface, not the definition of computer capability.


D32 verification refinement (2026-10-07): the ordered control stream owns active turn state; the HTTP response must not revive an already completed turn. Tool approvals remain visible for every proposal. Disable the SDK's random expression mutation so rendered emotion has one owner; use the page stage background. Explain local memory persistence, automatic source recording, bounded dialogue restoration and cloud/local-only isolation using actual runtime facts. Preserve privacy filters. Configured cloud chat starts with its cloud permission enabled; disabling it rejects new cloud turns and cancels active work through the existing cancellation path. Unsupported native-budget model configurations fail at the product launcher with an actionable explanation rather than accepting a configuration that makes every turn fail.

D32 privacy verification (2026-10-07): preference-derived context follows the same source privacy boundary as memory. Local affect appraisal may use local preferences; model-facing cloud context must omit preferences whose sources are local-only or unknown, and must not leak their subjects through affect explanations. Keep the original source metadata and schema. The real UI test uses isolated synthetic storage; the persistent product entry uses the original local store only after an on-machine consistent SQLite backup. No private chat is exported as verification evidence.

## D33 — Repair provider completion at its boundary (FIX-003, 2026-10-07)

Keep the LanguageModel/Core/HTTP/WS contracts and output budget unchanged. OpenAI-compatible responses with length, content_filter or unsupported termination fail through fixed ValueError subclasses so existing terminal persistence retains a safe reason and FailoverModel cannot retry them. Preserve partial text, but buffer all tool intents until valid completion; retain the existing partial-intent exception note for transport failures. SSE completion accepts stop/tool_calls or reason-less [DONE]; a bare EOF without either fails. Complete non-stream JSON may omit/null finish_reason for existing compatible providers. Cancellation takes precedence; no universal OpenAI termination requirement is imposed on other adapters.

UI preserves partial text and visibly marks failed/cancelled replies, including continuation failures with nonempty bubbles. It does not speak partial output as a completed reply. This corrects a demonstrated false-success path; it does not prove the root cause of historical cutoffs or authorize automatic continuation/replay. Official termination semantics checked against [Chat API reference](https://developers.openai.com/api/reference/resources/chat).

## D34 — One on-demand page session owner (FIX-004, 2026-10-07)

Preserve 300-second credentials, Origin/loopback bootstrap and Bearer checks. The page renews on demand through one single-flight owner using returned expiry and monotonic time; no perpetual refresh loop. All HTTP calls share it, including STT/TTS/cancel, preserving body types and cancellation. Retry once only for the exact same-origin gateway pre-accept expired-token 401; never retry ambiguous network errors, provider failures or accepted effects. Late old-token 401 cannot invalidate a newer token. Server issuance prunes expiry, caps active tokens128 and rejects capacity rather than evicting valid clients.

Keep healthy control/body connections during token rotation. Reconnect control through one bounded attempt/timer, fence stale callbacks, wait for authenticated snapshot before sending a new turn/approval, and synchronize active-turn state without replaying voice, tools or messages. Original body owner/fence remains unchanged. A failed connection request is not permission to resend an accepted operation.

## D35 — 修復既有語音caller的完成判定與分段交付（FIX-005 A/B，2026-10-07）

重用既有聲線／segmenter／owned worker，補局部completion protocol與有界plan，不新增Core音訊owner。final後分段、最多一段預取，等待實際ended才記全文成功；取消與未知結果不重播。限制與HTTP／worker欄位見CONTRACTS的FIX-005 A/B。每段80字等初值是待量測資源設定，不是已達成TTS首音一秒目標。

本機qwen-tts0.1.1外層會丟棄自訂stopping_criteria／streamer；WAV回傳前亦已裁掉codec EOS證據。因此只在owned worker內暫時觀察該talker.generate的原始result.sequences，保留原回傳、例外與finally還原，不修改第三方檔。Transformers4.57.3原始sequence保留sampled EOS；metadata同時記EOS／cap，缺證據fail closed，cache只能採完整版本。SDK版本與shape須驗，不能以40.88秒推定原因。[Transformers版本文件](https://huggingface.co/docs/transformers/v4.57.3/en/internal/generation_utils)

採獨立版本cache、不刪舊資料，A／B可分開精確回退。原本沒有可辨識已提交final-answer句子的契約，因此C仍需單獨確認，不用未完成文字提早講話；不改聲線、擴GPU workers或以換backend掩蓋缺失。

### D35 補充：已量測的 CUDA attention profile（2026-10-08）

在 RTX3050Laptop、現有qwen-tts0.1.1／torch2.12.0+cu130／transformers4.57.3上，固定原model／reference、22字合成句、seed、512上限，eager暖無快取正式樣本12.891／12.655s；CPU intra-op1／4沒有實質收益，REJECT該調整。SDK與官方Transformers4.57.3確認支持SDPA，實際model／talker／code_predictor／tokenizer四層皆sdpa；正式樣本8.158／8.133s。EOS正常，數值運算差異使63token／4.96s音訊改為59token／4.64s，不能宣稱bitwise相同或已完成人耳語意驗收；速度仍不達SLO。只採CUDA worker的attn_implementation=sdpa，CPU保留eager；同一effective值進cache fingerprint，互不讀取不同attention快取。無新依賴、backend／聲線／生成上限／Core變動。先做profile/cache反例，再改worker並真機重驗。證據：docs/evidence/FIX-005-2026-10-07/benchmark-inference-results.json、benchmark-sdpa-results.json；https://huggingface.co/docs/transformers/v4.57.3/en/attention_interface 。


### D35 補充：首段工作量有界縮短（2026-10-16）

保留既有原聲線、CUDA SDPA、512 codec 上限及正常 EOS／cache／owned-worker 取消契約。現有 planner 會把首句與後句合併到 80 字；改成首段最多 24 字並且不再合併後段，優先完整句、其次至少 8 字後的逗號等停頓或英文空格，沒有停頓時只切有界前綴。其餘各段仍最多 80 字，canonical 內容逐字重組相同、128 段／8,000 字／1,200 秒上限不變。plan 與 worker fingerprint 的分段版本同步更新，舊快取保留且不混讀。

安裝的官方 qwen-tts 0.1.1 `generate_voice_clone` 明示 non_streaming_mode=False 只模擬文字輸入，不提供串流生成；本切片不翻此旗標、不改 SDK、Core、worker 數或 Audio owner。CPU 測試只證明首段工作量與完整性，需以同一單 GPU 的冷／暖未快取及首尾人耳驗收判斷實際收益，不能把短段或 cache hit 宣稱速度達標。

## D36 — RI-002 同一catalog的唯讀能力說明（2026-10-09）

沿用ToolDescriptor／ToolCatalog與authenticated GET /v1/runtime。新增optional typed metadata與closed availability reason codes；舊positional descriptor／bool readiness及舊HTTP keys保留。未知欄位為null，availability probe exception不洩漏文字，unknown不提供model工具且dispatch仍fail closed。每次capture只讀一次trusted readiness predicate，同一snapshot產生當round工具及inventory；不執行executor／CLI／network／plugin。此metadata只作描述，不替Policy／grant批准，也不改既有full/ask與風險批准語意。

candidate模型在既有on_messages_ready checkpoint中更新first system message末端唯一SIRO-owned capability block；initial與continuation沿同次capture，不累積messages／改user-tool配對或將metadata寫成記憶。legacy保留舊model schema與prompt行為。UI從同一runtime API顯示人可理解的能力與停用原因，純textContent；不新增endpoint／registry／worker／依賴／DB migration。回退只撤本卡source/UI metadata與相關契約，保留原dirty voice/session修復及使用者資料。

## D37 — FIX-002 browser failure 與可讀主頁的局部契約（2026-10-10）

先取得隔離A/B真Chromium修前證據。既有driver把被擋image/script/iframe與主frame共用_blocked_url，導致可讀主頁整頁失敗；錯誤回路又只保留exception名。採最小同卡切片：browser專用ScopeViolation subtype攜closed enum reason（invalid_url／main_origin_denied／redirect_denied），可信orchestrator映回原error=ScopeViolation並在既有failed observation JSON加reason。ToolProposal同一model_observation投影供journal/native／legacy continuation使用，非browser例外維持舊契約，未知reason及例外文字不得外送。不新增DB schema／錯誤registry／授權抽象。

主URL仍只接受有效HTTP/HTTPS且無userinfo，原raw arguments與hash不改；Markdown在candidate proposal前拒絕。主frame越界或其redirect仍拒絕並丟棄受影響page，observe也檢查pending主frame拒絕，避免click/read回報舊頁成功。非必要越界子資源仍abort，原origin集合不擴張；主頁可讀時回傳optional load_status=partial、reason=subresource_denied，不能宣稱完整讀取。BrowserObservation新欄位附於四個原positional欄位後；candidate session與legacy stateless wrapper使用相同標記。UI用固定中文原因＋textContent。

驗收包括零B server hits、直接／redirect／image／script／iframe／主frame導向與取消，以及pool明確新navigate(B)仍依法重建scope。遵照[Playwright Request](https://playwright.dev/python/docs/api/class-request)的is_navigation_request＋frame/main_frame分類與[Route](https://playwright.dev/python/docs/api/class-route)的fetch(max_redirects=0)；無法分類的navigation保守視為主frame。當次私人Bing事件根因仍UNKNOWN；合成修復與乾淨public query/provider閉環各自記錄，後者未PASS不得解除自動研究gate。

D37 teardown補充：同卡新增本機慢HTTP response的真Chromium負向驗收；close/cancel原先均有未處理SDK listener TargetClosedError，cleanup自身約0.06s、沒有程序殘留。只加driver-owned closing旗標：關閉開始後新route直接abort，原route的Playwright Error只在已進入teardown時消化，live-route Error仍傳遞。保留route scope到browser實際關閉，不能提前unroute造成存取空窗；不新增owner／workers／deadline或重試。這解決已確認teardown例外，不宣稱修復兩次公網4s cleanup timeout；該阻塞步驟仍UNKNOWN，其他兩次instrumented public close正常不足以抵銷失敗。

## D38 — FIX-008 完整text-diff path集合與有限支援格式（2026-10-10）

只修既有PatchVerifier的入場辨識；不改protection清單、執行器、API、依賴或OS sandbox。修前protected delete搭配普通修改會漏判；唯讀Git2.53 metadata另證實numstat只報rename目的，timestamp／quoted escape與非canonical alias也不能安全直接比對raw blacklist。因此不以numstat作完整授權證據。

支援完整成對unquoted --- a/path／+++ b/path與至少一個計數text hunk；add/delete可有一側/dev/null。可有一致diff --git及validated index/new-file/deleted-file metadata；content-bearing rename需一致Git old/new及rename from/to。收集舊／新路徑first-seen聯集，protected任一側在copy/apply/check之前拒絕。hunk按old/new行數消耗，內容中的---／+++不能變成新檔header。合法一般modify/add/delete及符合此格式的rename仍可走原temp-copy驗證。

此有限dialect輸入只用LF行尾並以LF結束；CR、NUL、超過原500000字元上限或缺最後separator拒絕。標準「No newline at end of file」hunk marker仍支援，這與patch本身的行separator不同。這些格式限制明示，不把以前可能只在git apply才失敗的輸入靜默視為成功。

不支持timestamp／quoted／whitespace／backslash／非canonical路徑、binary/copy/mode-only/rename-only；矛盾header、畸形或截斷hunk、未消耗內容都rejected_invalid_diff，不能只略過一部分繼續。path需安全相對POSIX、無absolute／.／..或.git component；不把rawdiff重寫後apply。既有rejected_policy_change／rejected_unappliable／failed_checks／passed與report必填欄位不改。這是窄幅格式限縮，非通用Git parser；真source不套候選、same-user copy不是不可信程式sandbox，OS隔離gate保留。

## D39 — FIX-009 版本化完整 release manifest 簽署（2026-10-10）

修前 HMAC 只簽 version:digest，schema bounds 可在未重簽情況下放寬。沿用既有 ReleaseManifest／ReleaseManager／CLI staging caller，採明確 string discriminator signing_format="siro-release-manifest-v1"。缺欄位或 null 的舊 artifact 可讀，但驗簽拒絕；未知 format／額外欄位拒絕，沒有舊 HMAC fallback、自動重簽或新 signing service。repo 唯一產生 caller 是合成測試 fixture；CLI 仍讀既有 JSON，不更改 launcher 或部署。

ReleaseManifest.signing_payload() 是固定 UTF-8 JSON：sort_keys=True、separators=(",", ":")、ensure_ascii=True、無末端 newline。payload 含完整 declared manifest 除 signature 本身，包含作為 domain／version 的 signing_format、version、source_sha256、min_schema、max_schema；以既有 HMAC-SHA256 驗證。schema bounds 保留正整數語意並嚴格拒絕 bool／string／float，要求 min<=max；stage 入口重驗 typed object，不能把 frozen 或未驗 model_copy 當安全校驗。已有效完整簽署的固定 bundle 才能進既有 staging；digest 仍核對實際 bundle。

保留既有 compatibility-first rejection/status 與 activation／backup／rollback 流程；不相容範圍先回 incompatible_schema，同樣零 staging/backup/healthcheck/active/LKG effects。其餘不合法簽署回 invalid_manifest，invalid wire fields 在既有 model parsing 拒絕。驗收須獨立固定 payload/HMAC vector、逐欄位 tamper、JSON order、legacy 拒絕、invalid range/type、未知 format/field、actual CLI temp caller 與 zero effects，不能共用 helper 自證一致。

舊 artifact 只能在可信 owner 維護流程重新檢查 bundle 與完整 manifest 後明確重簽；本卡不執行重簽既有 artifact，不讀 key／私人資料／live pointers。FIX-009 局部完成不能解除 launcher consume、人工批准、OS 隔離或最新資料保留式 rollback gate。精確回退本卡 dirty-baseline patch 前需停 promotion；舊驗簽漏洞不作安全 fallback。

## D40 — FIX-007 approved package identity 與 owned snapshot（2026-10-10）

沿用 SkillManifest v1、InstalledSkill、SQLiteSkillRegistry、SkillDispatcher、WorkerSupervisor；不新增 registry/installer/resolver/runtime catalog。原 manifest_hash 欄位以明確 siro-skill-package-v1:<sha256> 表示完整內容身分。SHA256 使用 domain separator 與逐檔相對 UTF-8 path length/path、byte length/bytes、executable permission bits，排序固定；包括 manifest、schema、所有 source/module、資料與 dependency metadata。不同 package root 即使內容相同也不共享批准，root 另外綁 existing path_ref。

支援 canonical 本機 package root，拒絕 symlink、hardlink、非regular file、schema path escape、entrypoint 缺 source；已知 bytecode/native 副檔名不作支援的 package executable。只略過普通 __pycache__ transient directory，snapshot 不複製該 cache，避免舊 bytecode 換碼。讀檔使用 no-follow directory/file handles，捕捉同一份 bytes；最多512 files／1024 entries／32層、每檔4MiB／總16MiB，超限拒絕；不將這些資源設定當效能SLO。

install 只存 caller 與實際 package 完整一致的固定身分，預設 disabled；enabled=True 保留既有可信 owner API語意，不替生成碼批准。set_enabled=True 要重驗 current digest/root，不改舊批准來迎合換碼。舊64hex manifest-only rows原樣保留，is_enabled fail closed，enable明確提示需要重新驗證／批准；不 migration/auto upgrade/清資料。可信 owner 若重裝新的已驗 package，仍由既有明確 install/enable control flow處理。

Dispatcher 以 stored enabled id/version/hash/root 核對 caller，再在非event-loop thread捕捉與比對實際完整內容。用同一批已驗 bytes 建私有 owned temporary snapshot，worker只收到該snapshot，原 package 之後改動不能變成執行另一份內容；準備期間來源變更要拒絕，handoff後來源變更時可以執行已批准 frozen bytes，不宣稱執行變更來源。對 typed InstalledSkill 的 manifest/schema/hash/root 也比較，不能信任caller偽造 hash。handoff前重查 enabled identity以支援撤銷。失敗/取消/完成清理 owned snapshot；準備thread在取消時join並清理，不留下無owner副本。

原bwrap mounts／network denied／乾淨env／worker CPU/memory/output/concurrency/timeout/cancel保持。snapshot檔只讀並保留已簽 executable bits；不把同UID host視為被此copy隔離，也不簽整個可信Python/venv/OS環境或解決所有import collision。任意敵意生成技能仍需獨立sandbox/review/explicit enable gates，沒有本卡runtime接入或部署。先RED反例、再三個現有production檔局部修改，保留精確dirty baseline回退；回退前停技能dispatch，不把舊身份漏洞作fallback。

D40 snapshot admission 補充：既有 Dispatcher 自己持有最多8個 active snapshot/preparation slots，包含排隊於 worker semaphore 的 job，完成清理後才釋放；候位取消不建立 snapshot。這是新增owned副本的局部資源上限（最多128MiB package bytes on disk），不是新scheduler/background owner，也不改原worker per-skill concurrency。總體CPU/RAM/IO SLO未量測。

D40 concurrency identity 補充：原 WorkerSupervisor semaphore 也以 id/version/package hash 作key，避免同id/version明確重新批准後仍沿用舊concurrency上限。固定未變 package的原行為保留；cache retention未量測，不在本卡另造state manager。

## D41 — FIX-006 有界唯讀故障事實；理解品質仍獨立驗收（2026-10-10）

同配置provider的合成paired ablation先完成：既有greeting/記憶能力已正常，不再重寫Core規則；短提示＋自己的HTTPStatusError使單一自身故障案例從一般API checklist變成兩句已知/未知。廣泛長指引沒有稳定收益、語音更正仍ProviderOutputTruncated、未知效果重做語意未通過，因此不合併整段長prompt、不換backend/加token/自動重试，不把局部事實改善當整體理解PASS。

只在既有agent run repository加readonly projection、IntegratedCompanion composition加一段fixed fact。於candidate＋原session_restore_enabled＋非direct command分支、supersede之後且新run start之前取樣；只查同owned SQLite store/session的最新agent run，LEFT JOIN journal，先選最新再驗條件。較新的completed/active/legacy/不同privacy行必須抑制更舊failed行。只接受candidate journal v1、terminal/interrupted與failed/cancelled同時成立、當前privacy精確相同、canonical UUID、UTC可解析updated_at、0..900秒新鮮度。無owner欄位的現有single-owner store假設不擴為多tenant。

只有source_run_id/state/error_class/tool_dispatch_recorded/root_cause=UNKNOWN五欄；error用closed machine-name集合，未知/null/raw診斷全映UNKNOWN；派送紀錄來自EXISTS(dispatched=1)，不是執行/成功證據。SQL不選goal、messages、arguments、observations、backend或agent_steps，不增加DB欄/endpoint/cache/服務，不恢復failed user/assistant/tool intents。各自最多一筆，固定內容上限1024 UTF-8 bytes；原completed history/summary/privacy/budget/native pairing/權限/取消仍保留。

事實旁僅採短條件指引：追問自身錯誤時用短句陳述已知未知、承接更正，不給憑證教學或猜原因；有派送需先回讀結果，不能由metadata自動重做。這是模型提示而非新的授權guard，未知效果語意仍要真provider验收。原過度保證每則reply能念完/Live2D已連線，改為存在整合介面；readiness/complete playback需實際觀測。沒有新readiness服務，也不聲稱現在已取得ACK。精確source rollback不動DB/既有卡；FIX-006最多PARTIAL，全部語意驗收未PASS前不解除product gate。

D41 latest-row補充：獨立修後review及合成反例證實updated_at=''／'0000'會把較新無效行排到舊失敗之後；不能用尚未驗證的時間欄位選source。固定以既有agent_runs的rowid DESC選最後建立的recorded run，updated_at只供新鮮度驗證，不因舊run更新或格式排序復活舊故障。新增反例先FAIL；不改DB/index，也不弱化constraint。原unsupported version被DB CHECK拒絕，測試不造假插入；missing journal先在合成DB移除其call rows，保留production FK。

D41 bounded SQL補充：SQLite TEXT length遇NUL只計前綴；獨立review證實NUL-tail可把超長raw欄位載入Python（exact allowlist仍不外送，非已證實LLM leak）。SELECT長度守衛改以CAST AS BLOB的UTF-8 byte length，完整raw錯誤超64 bytes即NULL，不截前綴誤分類；UUID36 bytes／時間64 bytes同理。加入NUL-tail拒絕例，不更改原資料。

## D42 — FIX-010 unknown effects不能以新UUID取得auto批准（2026-10-10）

獨立合成反例已證實fullmode新call同cap/hash自動執行1次；現有old-proposal replay fence保留但不足。只在既有pending→approved交易中增加automatic guard，CURRENT pending/CAS先驗。對同owned store/session/capability的candidatev1 fenced journal、dispatch intent1與精確outcome_unknown：valid linked oldproposal的args hash相同，或binding無法驗證（null/orphan/cross-session/cap mismatch）則fixed PriorOutcomeUnknown，pending不變。LEFT JOIN ownership條件不能漏無FK的orphan。跨oldprivacy但零raw egress；不依old proposal/run state認定效果已知，不設TTL/historical cutoff、不把manual新批准當old resultresolved。

只有當前trusted ToolDescriptor.effect=read免額外重送hold（原full/manual/grants/schema/availability仍需原流程）；proposal.risk/名稱/argv猜測/模型/optionalmetadata不能免。resolve automatic=False維持manual相容，model auto路徑顯式True。controller先決定auto結果再發一次既有tool_proposal，fixed automatic_approval_blocked=prior_outcome_unknown；full UI顯示未知/可能重複並保留manual一次批准鈕，不假稱auto已批准。取消/fence先於progress輸出，batch一held一normal可繼續但run仍等人工。

只exact内容auto guard，不是semantic dedup framework/新state service/DB。依現行singlecontroller finish-before-new-run與既有dispatch cancel fence，不證明任意多writer post-approval競態。Page reload pending-card恢复已有gap另記，不拿reconnect卡保留當reload已完成。rollback先safe/manual、drain，逆精確source，保留所有ledger/DB/D41。

D42 missing receipt補充：fenced＋dispatched但observation SQL NULL或invalid JSON也屬無法确认的結果，固定manual hold；validJSON且非精確outcome_unknown維持原已知result語意。使用json_valid守衛避免malformedJSON讓批准檢查崩潰；不解析/外送rawobs。read exemption僅額外hold的分類，不取得新權限，仍由原catalog require/availability、fullmode/人為grant與driver執行邊界判斷。

D42 binding payload補充：獨立postreview另重現同owner/cap但指向不同args proposal的binding可逃hold。只看ID/session/cap不能稱validbinding，與原journal_owner的deep payload驗證不一致。修正前追加RED反例；在SQLite内對兩側最多65536 UTF-8 bytes、合法object JSON做json_tree(fullkey,type,atom)双向EXCEPT，保留nested/keyorder/Unicode等價而辨別array位置/typed值。超長/invalid/不同payload則linked無法驗證、同cap保守manual；CASE byte/JSON守衛不得讓badJSON先崩潰。沒有rawargs讀入Python或外送，不改表/limits/既有hash算法；currentargs仍用原arguments_hash授權。這修本卡候選的局部不一致，不推翻原RuntimeEvolution identity/replay設計，不另造semantic dedup。

D42 structural-location補充：修後正向例證實SQLite json_tree.fullkey保留原Unicode key escape，不能當canonical位置。改在SQLite內以每份tree的parent/key递迴构造JSON array path（decoded文字object key／整数array index），原id只作同document traversal。比較path/type/atom；integer/real另外保留document->fullkey取得的原number lexeme，避免超64bit integer轉float後碰撞。duplicate object keys不可當validbinding，需保守manual；不以字串取代escape或讀入Python。正常既有checkpoint/proposal json.dumps的numeric表示相同；不同numeric lexeme保守hold，不宣稱任意外來JSON numeric等價。先新增巨大integer與duplicatekey反例，再修source。

D42 numeric extraction補充：SQLite目前版本在包含literal double quote的object key上，document->fullkey可能NULL；不能把兩側NULL當numeric相同。numeric lexeme無法抽取的binding保守manual，保留pending／ledger，不自造JSON parser或降級atom值。新增wrongbound反例先RED；這類特殊key的number即使相同也可能需manual，明示保守限制。

## D43 — RI-003 明確owner的Linux single-process候選驗證（2026-10-10）

新增唯一services/tools/patch_verification.py verify_isolated_patch(project_root,proposal,profile="python-unittest-single",context=None) async入口與CLI `siro verify-patch PROPOSAL_JSON --project-root ROOT --profile python-unittest-single`。不接模型/自啟用/activation；不存在任意argv/profile/plugin/安裝依賴。只支援已驗Linux與system CPython標準函式庫single-process候選：固定compile projected .py＋stdlib unittest discover tests/test_*.py，必須至少一個test。CLI結果是未信任候選的本機review evidence，不是批准/部署。

Core只新增pure preflight_patch(proposal)->VerificationReport(status ready/rejected_invalid_diff/rejected_policy_change)，舊trusted PatchVerifier與新入口共享FIX-008 parser/protectedpaths。旧API仍只可信checks，不把copytree/cwd稱OS isolation；Core不import新driver。VerificationReport五欄及protected集合不改。

入場先preflight/profile/support；source只從canonical root下src/tests投影可見*.py，dot components/其他類型/private/config/DB/audio/Git/evidence/venv不讀不複製；改動只能落在支援的src/tests .py。No-follow directory/file handles捕捉normal single-link bytes，拒絕symlink/hardlink/special/changed-during-capture；最多512files／1024entries／32levels／4MiB perfile／16MiB total。來源整棵tree digest禁止；元資料僅證明捕捉時一致，不認證敵意同UID之後改host或自動promotion。捕捉非event-loop，取消時join準備再清owned temp，原工作區不寫。

可信git只在owned投影檔apply bounded canonical diff，潔淨固定env、拒policy/invalid/unsupportedpaths、unappliable。候選checks唯一owned execute_bounded_argv：wall10s／retained stdout+stderr64KiB、drain/PGID/repeatedcancel cleanup。bwrap獨立user/PID/net/IPC/UTS namespaces、disable userns、new session/die-with-parent、readonly projected candidate/必要system interpreter+stdlib/libs/固定trustedrunner；新proc/dev與8MiB scratch。原root/home/.env/private/DBus/host sockets不mount、環境不繼承。

trustedrunner放在候選外，system Python -I -S -B先載trusted標準庫、設no_new_privs及不可提升hard RLIMIT（AS256MiB、CPU5s、FSIZE1MiB、NOFILE64、CORE0），在第一次候選compile/import前安裝不可撤销seccomp：fork/vfork/clone/clone3、execve/execveat、socket/connect/其他escape syscalls拒絕；載入/resolve/filter失敗即unsupported且不跑候選、不host fallback。候選只能一個process；不把RLIMIT說成一般多程序aggregate limit，也不宣稱整套pytest/依賴/GPU profile可跑。trusted launcher固定overhead非已量aggregate SLO；完整multiprocess需delegatedcgroup另驗。

支援失敗應為固定unsupported_sandbox／unsupported_platform或rejected_profile，不吞成passed；所有effects owned temp/process，workspace_removed只有實際finally cleanup後才true。取消傳遞，不把cancel轉成功；unknown輸出不执行，不將candidate stdout當authority。固定runner/backend與profiles可回退停用；新CLI移除後保持原trusted入口/private data/registry/ledger，不退回host跑候選。

驗收先RED接口/caller與privacy projection，再真OS malicious import讀寫外部、socket/fork/exec、memory/CPU/file/output洪水、timeout/repeatedcancel/cleanup、policyrename/delete與unsupported failclosed；synthetic secrets/外部canary、無私人材料/8026/release操作。若個別限制不能實測就保持未驗gate，不增加抽象掩蓋。

D43 fixed support/status補充（實作前）：本卡只認證Linux x86_64、/usr/bin/python3.14及匹配stdlib/必要libs，未知OS/arch為unsupported_platform，缺runtime/git/bwrap/libseccomp或namespace/filter能力為unsupported_sandbox，未知profile rejected_profile，source/path/alias/limits拒絕rejected_source。wall10s到期failed_checks＋固定timeout，context cancellation/deadline保持既有exception傳遞。無test/輸出truncated不能passed。CLI verification passed exit0、已解析拒絕exit1、JSON/參數/input錯exit2；proposal JSON最多4MiB UTF-8、regular單link/no-follow檔，非法不印raw內容，Ctrl-C需cleanup後exit130。

明列bwrap --unshare-user搭--unshare-all/--disable-userns；seccomp bad-arch kill，額外拒絕setrlimit/prlimit64與escape syscalls，在hard limits設定後才load。-I忽略PYTHONPATH，trustedrunner安裝限制後才加/candidate/src及/candidate。socketpair/threads/IsolatedAsyncioTestCase/pytest/多程序不是支援profile；候選可偽造自己的test結果，passed不可作批准權。只把有量測的singleprocess界線當成果。

D43 writable/kernel-object補充：除8MiB /tmp外，sandbox root/proc/dev皆remount readonly，避免另寫top-level tmpfs；seccomp另拒絕memfd_create、SysV shm建立、perf_event_open與keyring syscalls，避免未納scratch/AS界線的kernel物件或繼承keyring入口。測試只試benign synthetic syscall／無效keyctl command，不讀任何hostkeys。git apply後對owned candidate再做同一source bounds驗證，patch不能把起始capture上限放大；該offloop驗證取消同樣join後才移除workspace。先追加RED實證再修source。

D43 cancel/session補充（真CLI反例後）：首個SIGINT在bwrap啟動時造成owned group cleanup超4.5s，不能宣稱取消PASS。原execute_bounded_argv已start_new_session=True；bwrap額外--new-session把namespace runner移到另一group，早期parent-death註冊前有逃ownedgroup風險。改只由既有owner建立session，移除重複bwrap setsid；stdin DEVNULL／輸出pipe／無hosttty mounts且保持PID/userns、die-with-parent及seccomp，仍無host controlling terminal。不能改cleanup期限或吞exception；須重跑actualCLI SIGINT、repeatedcancel及子PID消失，不成立則保留本卡gate。

D43 session隔離修後補充：兩個actual取消cases已PASS（0.90s），保持owner單次setsid。seccomp還需拒candidate自己的setsid/setpgid，不能在restriction後主動逃離owner group。驗hosttty不可開啟只用O_NONBLOCK立即close，絕不讀輸入；候選session改動先負向重現，再加deny。原processowner/cleanup時限不變。

D43 late-cancel補充：兩個新反例已證實checks成功但正在disk cleanup時，task取消可被join吞掉、context取消亦未末端檢查，使caller收到passed。修正常finally shield cleanup；若caller cancel，join完成後重新raise；cleanup後再檢查原context，token/deadline取消不得轉成功。保留準備cancel的join及typed cleanupfailure，不延長時限／跳清理。先2RED再修source。

D43 CLI repeatedSIGINT補充：完整子PID驗收重現第二次SIGINT後CLI exit130但尚有owned PID，不能把一次PASS當全部取消通過。Python Runner第二次SIGINT立即KeyboardInterrupt，loop shutdown直接cancel cleanup task可能截斷原PGID TERM/KILL流程。只在verify-patch command暫存並恢復SIGINT handler，所有SIGINT排為同一owned async task取消；不讓第二次signal直接退出cleanup，不改shared executor/4.5s grace。第一個signal早於task建立時記本地flag並在入口raise，正常完成後恢復原handler。須重跑real單/雙SIGINT完整PIDtree與所有cancel cases，不新增daemon/全域owner/重試。

D43 IPC資源補充（review後、修碼前）：private IPC namespace只能隔離名稱，不會將SysV semaphore/message queues或POSIX queue的kernel allocation計入AS／scratch上限。先用每類一個最小合成物件驗semget/msgget/mq_open；若成功立即IPC_RMID／unlink，不做壓力分配。確認可建立即局部漏口，將這三個creation syscall納不可撤銷deny，不擴multiprocess profile或宣稱aggregate cgroup gate已完成。

D43 CLI結束signal補充：verify task已完成而asyncio.run仍在關loop時，SIGINT handler只記interrupted，原入口檢查不再執行。用受控完成task／loop關閉時signal fixture先驗不得打印passed或exit0；同一command在恢復handler後、輸出前重查interrupted，收到中止就exit130。此為status局部修復，不改process owner／cleanup。

## D44 — RI-004 明確 owner 的待審 Markdown 清單技能（2026-10-10）

只接 `text.checklist.parse`（明示 aliases `siro.text.checklist`、`skill.siro.text.checklist`）的固定 stdlib 模板：owner 提供文字，解析有界 Markdown checkboxes，無檔案／network／process／credential／device權限。不是一般自然語言缺能力偵測或LLM程式生成，不能宣稱「computer.execute做不到」；review顯示它作為既有通用替代，不執行。

唯一新 services/tools/skill_candidates.py `SkillCandidatePreparer(catalog)`：`prepare(capability)` 先 capture 原ToolCatalog完整inventory，包括 unavailable/unknown/hidden；exact或明示alias命中即existing_available/existing_unavailable/existing_unknown，不建立workspace、不跑verifier。沒有同名typed能力才用固定模板，unsupported要求固定回覆。沒有新catalog／registry／executor，無fake successful traces或procedural存檔。

固定package沿用SkillManifest v1／capture_skill完整digest，精確四檔manifest/input/output/plugin；permission空、observe/network denied/read_only/concurrency1/process cancel。固定input只允許text，UTF-8≤16KiB、≤256lines；最多128tasks，每task≤256chars；output pending/completed字串arrays及counts。支援`-/*/+ [ ]/[x]/[X]`非空文字，跳過以三backticks／tilde開關的fenced區段，普通行忽略；不是完整Markdown parser。未支援外部deps／任意code/schema/profile/paths。JSON/provenance/review不放進hash package，以免自引用。

每次owned disposable workspace內capture exact bytes，再在獨立baseline tests建立fixed trusted unittest，PatchProposal只新增src/plugin.py，bytes與captured plugin相同；呼叫RI-003唯一已驗verify_isolated_patch，不傳真SIRO root、不host import。report須proposalID/changed_paths/workspace_removed綁同一proposal，package/fullsource/test/proposal digests和source provenance一併外部回傳。review payload包含四檔文字可匯出；無host root／私人輸入／policy/env資料。candidate tests仍不給authority，status awaiting_review≠security approval。

每個preparer只一個active task，busy直接拒絕，無queue／background loop／永久artifact／DB。準備/清理IO offloop、重複cancel join owned IO／process，成功後late cancel不回review；cleanup failure typed。cancel/close皆清此owner，不掃其他程序或私有資料。API token/origin gate、tools switch、legacy缺service拒絕；關閉tools需取消activeprepare、shutdown close；無auto retry／reconnect重送。UI明確準備/取消/匯出review，顯示未啟用與尚需人工審查，不提供approve或enablebutton；HTML以textContent呈現。

Gateway composition只把現有candidate catalog注入一個preparer，HTTP `POST /v1/skills/candidates` JSON僅capability，`POST /v1/skills/candidates/cancel`取消owned單job；runtime snapshot加當前是否可準備／busy的純metadata。這是明確owner操作，不新增modeltool或動到full autoapproval。**零registry install/set_enabled/dispatch**，既有installed技能不變；僅查typedcatalog，未聲稱已遍歷installed registry。真正security review／approval／enabled worker隔離／catalog接線仍RI-004 remainder gate，RI-005發布 gate不變。

先新增RED契約/actualOS/HTTP/UI反例，再分service、thinGateway、UI各檔實作；保存exact dirty baseline，驗counter零工具/model/registry、existing unavailable不繞、projection binding、unsupported/cancel/busy/shutdown、full回歸与source精確回退。沒有8026restart／private chats/DB/WAV/key／正式部署。
## D45 — FIX-011 trusted worker owned lifecycle repair（2026-10-11）

RI-004 actual worker接入前，合成probe確認existing WorkerSupervisor stdout/stderr洪水使1.5s逾時無法返回（外層5s才終止），cancel during spawn/stdin留owned bwrap/worker，fork child可setsid離開PGID。這是既有trusted-local API的IMPLEMENTATION_BUG/TEST_GAP，不是已證實私人產品regression。先修最小parent lifecycle，不把trusted worker升格untrusted認證。

將既有bounded argv process owner移到下層adapter，services.tools.execution保留原API/errors/context及私有signal測試相容wrapper；不是再造executor。WorkerSupervisor沿用manifest/schema/concurrency/registry與舊trusted source/runtime mounts，只以同一owned helper執行，移除bwrap --new-session、加入PIDnamespace與die-with-parent，使worker descendants結束隨owned namespace。CPU/stdlib/seccomp正式skillprofile為後續獨立slice，本卡不把trusted允許fork/exec當safe generated boundary。

輸入不再寫未受控stdin：64KiB有界JSON，以owned offloop temporary read-only request.json獨立mount到/request.json；skill_worker從明確trusted env選取此檔，保留舊stdin入口但read有界。parent preparation/spawn/collect/TERM-KILL/cleanup均在取消owner內；單次及重複cancel需join，latecancel不能成功，cleanupfailure typed且不洗掉主語意。total rawstdout/stderr有界drain，不因先waitprocess造成pipe堵塞。無default grants/policy／registry／DB／model/UI／8026改動。

FIX-011驗收後才能推RI-004 strict single-process worker；新的seccomp/mount profile不fallback trusted path。Task歷史不重編。

## D46 — RI-004 固定 stdlib single-process worker（2026-10-11）

FIX-011已1,151PASS與exact5回退驗收。下一窄切片只驗真正worker，不install/enable或改產品catalog。`WorkerSupervisor(profile="python-stdlib-single")` 顯式選用；預設trusted-local保持D45相容，未知profile拒絕。strict failure無trusted/host fallback。

重用RI-003最小runtime mounts／bwrap argv與不可逆restrictions到lower adapters，原patch service/runner保留thin delegates與private test seams；不得复制第二套sandbox或反向import service。Linux x86_64／systemCPython3.14 stdlib限定；package精確manifest.json/input.json/output.json/plugin.py、固定python:plugin:run、permissions空／riskobserve／read_only／networkdenied／concurrency1／processcancel／compensationnone。limits memory16..256MiB、CPU1..5s、output≤131072bytes、timeout≤10000ms；其他profile/依賴/權限拒絕。

trusted runner在candidate之外，先載trusted stdlib/設定no_new_privs、hard RLIMIT與same seccomp deny，然後才import plugin；limits從readonly trusted config取得。hard CPU等於soft，不可提高。owned offloop捕捉完整package並核對suppliedidentity，用同批bytes寫readonly/canonical candidate；readonly boundedrequest置trusted目录外於packageidentity。無venv、whole/usr、production source、home/private/socket mounts；8MiB scratch、root/proc/devreadonly，拒socket/fork/exec/session/IPC/keyring及limit提升。仍不聲稱aggregatekernelRAM/cgroup/任意生成碼已安全。

使用FIX-011唯一process owner；先固定--probe確認restrictions可用，probe/execution共享manifestcollectdeadline，任何unsupported不import候選、不降級。strict prepare/spawn/run/cleanup repeatedcancel join；latecancel不成功、cleanupfailure保留。Dispatcher registry批准/frozenbytes仍沿原流程，直接supervisor僅為trusted developer verification入口、不提供新modelauthority。

先REDAPI/profile/staticidentity/OS反例，再最小實作。真OS驗固定D44parser輸入→輸出與synthetichostcanary/env/net/fork/exec/session/limits/IPC/outputflood/CPU/AS/scratch；實際PID與取消/offloopcleanup同驗。獨立review、完整回歸、exactsource回退後才解除此profile接入門檻；產品serverheldreview/明確批准/install-enable-revoke仍下一切片。

## D47 — RI-004 固定技能的明確 owner 安裝與啟用（2026-10-11）

D46 strict single-process worker 已 VERIFIED；本卡只把 D44 固定 checklist 模板接進既有 registry/catalog/orchestrator/dispatcher。不是任意生成、依賴安裝、模型自行批准或發布。沿現有 skills table，不改 Core、policy/grants/schema、模型/聲線、release 或預設 trusted worker。

Server-held review 只有一份，15分鐘 monotonic TTL、runtime owner epoch、完整四檔/來源/tests/proposal/evidence 綁定；客戶端只傳 review_id/package_hash，不接受檔案、schema/path 或自報 PASS。實際 owner 審閱後按安裝，只新增不存在的同版 registry，初始 disabled；另一明確按鈕 enable。重複/衝突同版不得覆寫 hash/path/state。既有 install UPSERT 保留相容；新增 insert-if-absent 与 expected-identity CAS，撤銷即使檔案毀損也可 disabled。

無 dormant descriptor 阻擋第一次準備。精確批准/managed package 才 additive catalog registration，重複名稱拒絕、deepcopy/capture穩定；disabled/revoked descriptor 留 unavailable。實際呼叫沿原 tool proposal/approval/authorized ExecutionContext → strict dispatcher，沒有直接執行 endpoint 或第二套 executor registry。可信固定 parser 對 text 與 output 的 nested/counts bounds 做局部檢查。

Control single owner；IO/SQLite mutation cancellation 必須 join，再回應；tools-off/revoke/close 先阻 admission，再取消並等待所有 active/queued jobs。期限與取消 token 傳遞，late成功不得復活。startup只恢復固定 managed path 的完整 exact template/receipt/registry identity；未知 row/receipt/path fail closed，無自動製作或修復。回退先停用/回收 owned jobs，source exact4既有 +新檔 reversible；不倒回私人DB/最新資料。先 contracts/RED、真臨時SQLite與OS/HTTP/UI、獨立review/full regression/source rollback，再標驗收。


## D48 — RI-005 / FIX-012 code rollback 保留最新資料（2026-10-11）

Original T32 rollback 將code pointer與whole DB restore綁一起，原測試明確要求after-release寫入消失；這是ORIGINAL_DESIGN_ERROR，不強迫實作繼續服從已被新資料保留需求否定的契約。D39完整簽署維持，僅撤其保留舊資料回退語意。最小更正：ReleaseManager.rollback只回code pointer，永不restore/replace/initialize/migrate DB；已有獨立siro restore保留明確資料還原，不在本卡執行或修改。

New stage 將既有完整ReleaseManifest保存於root/manifests/version.json sidecar，位於signed bundle之外，先於active pointer保存。版本已存在則拒覆寫，保留原可信rollback target；沒有舊artifact自動re-sign/信任升級。Rollback只接受strict semver LKG、完整sidecar signature與exact version/source digest，拒symlink/aliased receipt與target source；未知/壞receipt拒絕，從不按LKG的database_backup自動讀取或還原資料。

有database時，僅mode=ro SQLite查schema_migrations的嚴格遞增完整prefix（最多4096），不能用caller current_schema猜live DB版本；missing/corrupt/unknown metadata固定schema_unknown，future超目前manager支援或target min/max外為incompatible_schema。沒有database則保留既有trusted current_schema相容檢查。這是pointer元件的snapshot gate，不是假造stopped-writer reservation，也不证明舊binary能啟動/loader checksums/實際migration/health。Launcher consume version、single-writer owner、shutdown/start/readiness與latest-data rollback integration仍BLOCKED；不啟動/部署現用服務。

先定契約與RED cases，再修改唯一production releases.py＋原錯誤fixture＋一新test。保留latest conversation/memory/ledger/WAL與所有D47 source，不新增updateframework、schema engine、scheduler、lockservice或policy。source-only回退不能用來恢復旧危險data-restore行為；實際operator不得呼叫舊rollback，資料一律保留。

D48 identity supplement before production: actual staging bytes after trusted healthcheck must still match original complete manifest before capturing immutable sidecar; test mutating app.txt must first reject. This repairs the same persisted rollback-authority binding locally, not a new check runner.

## D49 — FIX-013 還原先驗證副本，再取代資料（2026-10-12）

D48 真合成 probe 已證 `SQLiteStore._restore_sync` 先 backup(live) 再 checksum/migration，失敗仍遺失 latest rows；這是 IMPLEMENTATION_BUG/BAD_INTERFACE/TEST_GAP，原設計要求資料一致，不另造 architecture correction。最小修補限既有 SQLiteStore：mode=ro 來源→owned temp candidate→原遷移與完整性驗證→SQLite backup promotion。Shared apply_migrations/SQL、ReleaseManager D48、CLI/ZIP API、Core/權限/模型/UI/launcher/依賴不改。

Restore-local applied-version validation 拒絕 unknown future/gaps/type-invalid metadata；不因既有 apply_migrations 忽略未知版本而擴張全球 migration abstraction。以原 per-store writer lock 加 owned offloop join，取消可停止未完成 copy、完成 commit 後只能回報取消並保有收尾，不偽造撤銷結果。Cleanup 拒絕要可見且不得洗掉原 migration error。先 RED 再實作，保存 266-file dirty baseline、真 SQLite 與受影響回歸、獨立 review、exact source 回退；不讀 private DB/WAV/chat/keys、不重啟8026、不發布。

D49 independent-review supplement：新 shield 等待方式在 Python3.14 late cancel/primary error race 會額外記錄 shielded-future error。分類同卡 MINOR_FIX/LOW/TEST_GAP，先已有真 SQLite case 加 loop handler 作 1 FAIL/1 PASS RED；只改 `asyncio.wait((job,))` 等待 primitive 和移除不用的 error catch，保有原 lock/join/primary-result，不新增 abstraction 或吞 error。重新凍結實作、全回歸與 source-only 回退；初次全套為 pre-supplement 歷史結果，不當 final。

## D50 — RI-005 單一受管資料 owner（2026-10-12）

D49局部restore已1,483PASS，下一窄slice沿原singlewriter requirement，不另造updater或schemaengine。實際gateway main在lifespan前initialize DB；CLI demo/backup也可寫。per-store asyncio.Lock/PIDfile不足跨程序maintenance gate。加一個lower OS fd context，在真正Gateway/CLI composition入口保有nonblocking exclusive flock；Core/SQLite/ReleaseManager不引用OSdriver、不重入鎖，existingAPI與原body保留。

D49負向驗收要求壞backup不建立target directory；data-parent sidecar先mkdir會regress，所以採固定帳戶state namespace＋canonical DB SHA256 key，明示空coord artifacts，永不unlink lock。不能用TMPDIR/XDG/HOME env作權威，systemd PrivateTmp與shellnamespace可能不同。沒有PID資料/新lease服務/權限或授權變更。Linux sameUID/localFS只證受管process互斥，不證所有SQLiteconnection唯一或舊版/external已停；first adoption需另有真stopped-old-owner證據，本輪不重啟現用服務。

Busy failclosed且zero DB/pointer/config/provider effects；同步外層context包asyncio.run讓default executor cancellation/join與D49cleanup完成才close。Normal close而不LOCK_UN，fork持fd保持busy；CLOEXEC防helper exec延長lease，owner不跨launcher exec。先actualOS/caller RED，最後独立audit/fullregression/exactsource回退更新status；nextactual approved launcher/version/readiness仍獨立gate，不以lock綠燈冒充部署。

D50 pre-implementation correction：獨立actual prototype已否定「asyncio.run退出一定完整join」；Python3.14 Runner repeatedSIGINT及其300s timeout可使outerlease先close、oldIO晚寫覆蓋下一owner。不能僅文件縮範圍後宣稱stopped gate。最小仍在同owner resource：顯式factory為managedloops配置其stdlibdefaultpools，退出先不可被mainSIGINT打斷的owned jointhread完成各poolshutdown，main repeatedinterrupt保fd并最後傳原error/interrupt。Local runtime resource無globalregistry/新executorservice；加入必要true mapped CLI反例，Gatewayinit與uvicorn同owner不同ownedloop都覆蓋。真正job未join不釋放，join失敗failclosed直到process exit；不修改D49SQLite或legacyCore。

D50 / FIX-014 verification correction：原singlewriter設計仍有效，這是IMPLEMENTATION_BUG/MISSING_INTEGRATION/BAD_INTERFACE/TEST_GAP。新CLI owner只保source而backup實際replace explicitdestination；真child持destination lease仍被覆蓋、inode變動、oldconnection/freshread不一致，REQUIRED_FIX/HIGH。本卡不以局部綠燈放行。最小增加同resource的optionalwrite_target（backupdest／restoreconfig），有序去重key、partialfailure清理、同一IOjoin後closeall；不建lockmanager/registry或改低層backup/restore。另actualselfZIP backup能把siro.db改成ZIP，與config自覆寫角色一併先RED拒絕。Source-onlyrollback保全部資料與舊ownerstate，不重新允許危險caller；不增加ARCHITECTURE_CORRECTION，原Runtime Evolution設計沒有被否定。

D50 / FIX-014 final temporary-write correction：獨立actual ZIP probe證實fixed destination.tmp/config.tmp可刪除readonly input，或靜態alias使final target成selfloop；root新增8actual RED（temporary-target-before-all.log），包含自身DB與正在受管foreignDB暫存alias。此為同一confirmed missing-write-scope/collision根因，不新建RT或重設operations。原context僅增加optional temporary_write_target，最多source/explicit/fixed-temp三份canonical FD，仍一次有序去重partialcleanup與joint ownedIOjoin。只有ZIP caller依既有with_suffix(suffix+".tmp")捕捉fixedtemp；raw SQLite exclusive mkstemp不新增key。Temporary不得canonical等於sourceDB/readonly settings或archive/explicitfinal；正常明確distinctpaths保持。兩個write target全部持有到actualIOjoined；未知join仍保全部FD，不能nested提早釋放。Final三key/alias/repeatedSIGINT與全套必須重驗；歷史兩key綠燈不代表完成。

## D51 — FIX-015 backup cancellation owns actual IO and staging cleanup（2026-10-13）

Confirmed unchangedbackup_to bareto_thread exitswriterlock/ZIP TemporaryDirectory beforethreadjoined; trueCLI1/3SIGINT leavesrecreatedstaging/DB/WAL/SHM. REQUIRED_FIX/MEDIUM，IMPLEMENTATION_BUG/MISSING_INTEGRATION/TEST_GAP；不是D50OSownerfailure。只existingSQLiteStore backup_to/_backup_sync，新18focusedtests＋syntheticactualsignalprobe；operations、D49restorebody/SQL、D50adapter/CLI/Gateway、Core/policy/identity/providers/voice/UI/launcher/deps全保留。

Backup async同D49retainedjob/asyncio.wait/result：writerlock持到actualoffloopwork/explicitconnectionsclosed/cleanupresolved，repeatedtaskcancel不能提前放棄；primarybackupfailure先於pendingcallerCancellation，無unobservedduplicateerror。Backup-local ThreadEvent在knowncancel時set；private _backup_sync新增optionalcancelled=None，directoldsingleargumentcaller/正常publicAPI保留。Beforemkdir、nonDONEcopyprogress、beforefinalpublication檢查cancel。Copy的SQLITE_DONE只代表ownedtmpcopycommit；finalos.replace前仍可拒，不破壞prioroutput。已finalpublished後cancel不得假稱回滾，需readback不自動retry。

Exactownedsource/target都必須嘗試explicitclose，close/unlink失敗保留原typedprimaryerror並附type-onlynote；無primary的cleanupfailure必須可見，不吞/假cleanup成功。Finaloutput只在copy/integrity/connectionclose成功後原os.replace發布；不改backupformat/一致性檢查、不新增manager/executorservice/schemaengine。ZIPcontext由既有operations在backupresolved後正常清理；若hardRunnerprocessSIGINT打斷coroutine，synccancelguard與D50ownedpooljoin仍須真實驗到staging無late重建/無orphan，不能只用mock或套D49結論。

Tests distinguishdirect1/3cancel/writerqueue、actualmulti-pageSQLite(nonDONE/DONEtmp)、rawlatepublishedcommit、typedcopy/close/unlinkrefusalcontrols，和trueCLI1/3SIGINT。Fences/cleanup失敗/未知OSIO不可標DONE或重送；不做全SQLite連線掃蕩。不操作live8026/privateDB/chat/WAV/key/models/GPU或正式deploy。Exactsource-only rollback保latestdata；cap/backupretention/powerloss/oldunmanagedowner/真正signedlauncher版本/readiness/批准handoff門檻仍保留。

D51 pre-implementation process-cancellation refinement：真SIGINT審查顯示Runner.close會cancel_all_tasks，ownedto_thread Task也可能被全局cancel而誤判thread已完成。Backup-local retainedjob用原loopdefault executor的Future（run_in_executor＋copy_context.run保持to_thread context傳播），asyncio.wait不把caller取消傳到future，也不是all_tasks成員；同一ThreadEvent跨已知cancel到syncguard。原D50ownedpools/owner不改、不新建executor或manager。Actualprocess3SIGINT可打斷Runner.close，syncfences＋原ownerjoin仍需probe證實工作完成/staging清除/無遺留；不能把Future選擇當作證據或改D49restore。

D51 verification correction（local caller only）：firstSQLite-onlyguard已19cases與真8casesdata/stagingPASS，但所有3SIGINT進Runner.close的cases有Taskdestroyedpending警告。MINOR_FIX/LOW，REGRESSION/MISSING_INTEGRATION/TEST_GAP，不是新資料loss；不能遮warnings。修正範圍最小允許CLI既有_backup wrapper在mainthread的單次backup operation臨時把SIGINT轉成該ownedcoroutine.cancel，反覆signal仍等backup IO/cleanup；finally恢復原handler。Signal導致的CancelledError才轉原KeyboardInterrupt/130；普通callerCancelledError/primarytypederror保留，其他commands/Gateway/OSgrant/全局永久signalpolicy不變。新增5focusedcallerrestoration/primaryerror/threadfallbackcases＋更新真8SIGINTprobe。無新的Runner/manager/framework；sourcebackup與CLIbeforebytes捕捉，exact4sourceonlyrollback必須驗。

D51 actual-selector correction：true signal初版8cases與既有D50backup init2casesRED，customhandler缺stdlibRunner對blockedselector的threadsafewakeup。ConfirmedIMPLEMENTATION_BUG/REGRESSION/TEST_GAP；只補同loop.call_soon_threadsafe(noop)，不改D50測試/owner/shutdown、不另建Runner。CLIlate-signal/body-success補第6case；actual8＋原全部caller＋全套重新綁final4source，舊controlled24PASS不算finalacceptance。

## D52 — RI-005 signed source launcher限定接入（2026-10-13）

Current launcher imports installed working source and health.ready has no executed version. Reuse ReleaseManager complete signed receipt and actual readonly schema through one public read-only resolve_launch_target; no second updater/signature format/permission grant. Explicit operator opt-in SIRO_RELEASE_ROOT uses existing signing key env only in parent. Fresh -I/-B child imports selected package/Core/Gateway and validates origins; signing key omitted from child env. Original cwd/data/resources kept, absolute data captured; signed code never self-builds/provisions or writes bytecode. No fallback to installed source when a selected package fails.

New immutable VerifiedRelease is passed explicitly at composition, not an env version label. Actual origin and current data schema rechecked under original D50 owner before startup; same-schema source launch only, required migration refuses instead of implicitly altering data. Existing rollback schema SQL fact locally extracted for reuse, old retention semantics remain. Ready publishes version/digest only after actual startup; default health shape unchanged. First-adoption unknown writer absence, maintenance→exec CLOEXEC gap, post-verification sameUID package mutation and formal approval/deploy stay blocked; not fixed by a healthy pointer or advisory SQLite lock. True synthetic two-version source/HTTP/latest-data rollback and negative gate evidence required; no real service/key/data/model access.

## D53 — FIX-016 restore the existing CI contract（2026-10-13）

GitHub push run 38356354040 stopped at cargo-fmt missing: minimal toolchain manifest omitted tools already required by scripts/check. Declare existing rustfmt/clippy components without a new setup layer or dependency/version change. Original secret gate also rejects six public tokenizer pins; independent official downloads matched all five file hashes at the pinned revision. Accept only exact reviewed findings bound to the unchanged profile blob; new/changed secret findings remain failures. This is REQUIRED_FIX/MEDIUM, MISSING_INTEGRATION/INCOMPLETE_TASK/TEST_GAP, not runtime architecture drift or a reason to redesign Core. Python3.12 pre-install vs actual pinned3.14 is TECH_DEBT; leave that unrelated hygiene unchanged. Full clean CI and exact remote head must be verified. No production code/deploy/private data access.

D53 remote verification refinement（2026-10-13）：f253dec run38388506116 passes missing-tools/fmt/build then Rust unit fails at linux.rs323: /usr/bin/python3.14 absent on Ubuntu's uv-managed3.14 runner. Confirmed TEST_GAP/INCOMPLETE_TASK, same CI card MINOR_FIX/LOW subfinding; not production LinuxDriver bug. Permit only three interpreter literals in cfg(test) process fixture to /usr/bin/python3 (print/time.sleep need no3.14-specific API). Retain every shell-denial/timeout/start/list/stop/ownership assertion and all production bytes before cfg(test); no symlink/system provisioning/runtime PATH fallback/version/lock change. Capture original Rust file in baseline before edit; rerun fmt/all Rust checks and exact remote head. Python strict-worker3.14 supported-profile gates remain unchanged.

## D54 — FIX-017 defer optional Kokoro SDK import until owned rendering（2026-10-13）

Actual cloud owner-contender exits1 with the correct Busy message plus ONNXdevice-discovery warning. Independent fresh-process importguard confirms Gateway module import requests kokoro_onnx before any data-owner acquisition; broken SDK can prevent Busy error entirely. This violates D50 no-provider-initialization-before-owner invariant (REQUIRED_FIX/MEDIUM / IMPLEMENTATION_BUG,MISSING_INTEGRATION,TEST_GAP). Minimal local repair is in existing TTS only: Kokoro annotation import under TYPE_CHECKING, runtime import inside existing _render_sync model-is-None branch already running offloop; no new loader/provider abstractions. Preserve model/create arguments/voice validation/cached model/lock/cancellation/output/error behavior; normal render still uses installed same SDK. Do not weaken Busy stderr assertion, lower loglevel or swallow warnings. Fresh subprocess importguard tests must prove zero optional SDK requests/GPU/weights before owner, proper Busy/report behavior, positive synthetic SDK render inside worker thread/cache and unchanged typed errors. Gateway/main/owner/oldtests/deps/other audio behavior unchanged. Exact original TTS capture, focused audio/owner regressions, complete suite and source-only rollback required; no real model/voice/GPU/private/live operation. This changes one production leaf only; FIX-016 can no longer certify overall CI alone and stays BLOCKED_BY_FIX: FIX-017 plus supported runner environment until remote actual PASS.

D53 supported-runner / portable-fixture refinement（2026-10-13）：Actual2324b35 remote full Python yielded54FAIL/1541PASS/107SKIP, including52 unsupported native sandbox failures and102 extra environment-skips. Official ubuntu-26.04 x64 is GA and suppliesnative systemCPython3.14; permit existing workflow label26.04 plus signedapt python3.14/bubblewrap/libseccomp2/apparmor and real namespaces preflight. Preserve all sandbox flags/runtime paths/profiles/negative tests; never disable globalAppArmor/userns restrictions, setuid bwrap, runpytestroot or add skips. Only scoped official bwrap profile may be loaded if needed. Existing3.14minor/uv/Rust/NATS/locks/checkcommands keep.

Original quoted numeric-key test assumes oldSQLite json_extract alwaysNULL. Independent original guard passes true3.46.1 and official-source-verified3.50.4 (NULL vs correct exactstring), retainingPENDING/DBdump/zeroeffects. Confirmed TEST_GAP/MINOR_FIX, no productionSQL regression. Permit only test rename unextractable→quoted and intermediate extraction expectation None OR correct respective exact numericstring; preserve every wrongbindingmanualhold/effects/ledger assertion. No versionbranch, skip, SQL/migration/guard change. Before snapshot captured. FIX-017 owns separateconfirmed eagerKokoro import production leaf correction; FIX-016 overallremote remainsblocked until both and supportedenvironment exactheadfullpass, only original5provideropt-inskip allowed.

D53 final VCS-metadata scope refinement（2026-10-13）：Actual56d0683 run38392435450 nowpasses allRust/static/schema and1702Pythoncases/5originalopt-inSKIP/7warnings, all102previousenvironment-skippedcases executed. Sole last failure is .git/FETCH_HEAD:1 HexEntropy for actual public commit ID; clean git-archive harness had no.git and missed it. This is generated administrative Git metadata, not application source; permit only adding exact .git directory component to existingscanner exclusions. Do not whitelistarbitrarySHA/FETCHcontents or skip.githubliveworkflow/.gitignore/appsource. Add actual-scanner regression: sameCHECKregex excludes.git/FETCH_HEAD but new synthetic secrets in application/.github/.gitignore remain findings andfailgate. Keep all runtime/oldchecks/otherexclusions/pins/locks intact. IndependentFIX017 owner-import invariant is locally and supportedremote full-suiteverified; wholeCI remainspending finalmetadata correction exact-headresult.

## D55 / 2026-10-13 / accepted / RI-006 read-only proposal

One existing D41 fact supports a useful investigation view without another scheduler, storage schema, model route or updater. Start with HTTPStatusError only; the recorded class cannot identify a component, status code or root cause. Therefore the output remains DEFER / needs investigation, without an invented diff, immediate FIX or auto retry. Re-fetch canonical evidence for every authenticated GET and clear transient UI on new activity/disconnect; no private payload or automatic export. Real patches continue through existing PatchProposal → D43 isolated verification → human review and separate RI-005 release gates. Scope, gates, acceptance and source-only rollback are in D55; no changes to D41 SQL or old test thresholds.

## D56 / 2026-10-14 / accepted / FIX-020 release digest framing

A true two-tree probe invalidated the original source digest identity; seal/copy would freeze different bytes sharing the same v1 signature. Local repair precedes new launch abstraction: explicit v2 framed source digest and manifest tag, with v1 inspection unchanged and v1 execution denied. Reapproval is explicit/new version; no silent hash or trust migration. CONTRACTS D56 and ARCHITECTURE_CORRECTION record scope, compatibility, fixture-only updates and acceptance. RI005 remains blocked until this repair; immutable namespace/graceful lifecycle/adoption/handoff still need their own evidence.


## D57 / 2026-10-14 / accepted / T19-T20 product goal loop

Accept the owner's architecture audit F1: retain the existing foundation but shift investment to a visible durable goal loop. First profile reads 1–5 explicitly selected workspace text files and inventories sourced TODOs. Reuse GoalService/Planner/goals, add nullable typed metadata and one fixed caller; no second store/planner, generic scheduler or model-driven full execution. Keep release/autonomy/quality gates separate. Limited file reads require a local Rust leaf repair before background use; no directory scan. CONTRACTS D57 fixes approval, CAS, lifecycle, restart, limits and actual product acceptance before implementation.

## D58 / 2026-10-15 / accepted / RT-005-FIX-02 cancellation reserve

True full cancellation5.090748s and controlled baseline/candidate300ms journal-delay RED invalidate the old D22 assumption that4.75s handler waiting leaves adequate room in a5s controller gate. Locally reserve1s only for all-arguments-only cancellation; keep contextual/mixed4.75s and argv4.5s unchanged. Retain unknown/fence/late ownership, original user deadline and original tests. No change to Integrated/SQLite/backend architecture. Separately, D57's old latest-schema13 fixture moves to the fixed journal13 slot/name, preserving all compatibility assertions; no SQL/release-bound changes. CONTRACTS D58 and ARCHITECTURE_CORRECTION define proof and scope before repair.

## D59 / 2026-10-15 / accepted requirement, implementation planned / T10-UI-01

使用者要求把介面重設計加入未完成，明確不要所有內容放同一畫面，角色存在形式參考 VPet。決定沿同一應用與既有 API，將對話、任務、記憶、能力與設定分成獨立工作畫面；取代 EXPERIENCE §4 對單長頁集中全部功能的允許。frontend-design 與 Hallmark 作設計／檢討依據，不新增 runtime 框架。VPet 借鑑角色活動、小氣泡與分離控制窗，不搬其 WPF 或假稱現成 Live2D／Linux 支援。

角色、宿主、動作沿既有 Companion plan：一個 Identity／body／音訊 owner，表情／嘴型／位置各守來源，缺少的動作由我們製作驗收。網頁先分頁，不等待桌面或自主更新全部完成；原型、網頁、真平台、資產各自取證。現有 Core、GoalService／Planner、DB schema、批准／取消／unknown、權限與 release gate 不變。新增視窗／body 契約如有必要，開工前再補窄幅相容決策，不由本規劃自動授權。

產出與切片：[INTERFACE_REDESIGN_PLAN](runtime-evolution/INTERFACE_REDESIGN_PLAN.md)、TASKS 的 T10-UI-01；狀態 TODO / Planned Only，未執行原型或 production 改版。逐步撤新前端／宿主／資產即可回現有入口，保留最新資料；T／RT 歷史不重編、不以規劃取代 DONE 證據。

D59 第一切片施工界線（2026-10-15）：沿既有 HTML／JS，有限 hash routes 切換獨立工作畫面，原 DOM 常駐、非目前畫面設 hidden＋inert。這修正規劃「只掛載目前頁」的過度限制：原 WS／非同步回呼仍引用原節點，保留節點可避免為導航重寫所有 handler，也不會讓所有內容同時可見或可聚焦。共用 session／control／iframe／audio；切頁不作網路請求或 mutation、不重置輪詢／情緒／語音，不自動進任務或批准。停止回覆與語音控制移至共用 shell；電腦提案以可達提示引導，不搶走正在輸入的畫面。第一切片只改 index.html、必要新導航測試與文件／合成證據；Core、Gateway、DB、權限、providers、資產及依賴不改。真桌寵仍按獨立 gate，未接入能力不能由新版 UI 冒稱完成。

D59 第一切片結果（2026-10-15）：九畫面已接既有產品，333前端PASS、三次真main／Rust／SQLite與24 CUA檢查，source-only隔離回退已驗。[報告](evidence/T10-UI-01-2026-10-15/REPORT.md)。只認定網頁導航／移轉LOCAL_VERIFIED；T10-UI-01整體PARTIAL，真Live2D切頁／原生桌面／動作包及完整產品體驗不由此放行。file預覽停用控制且不bootstrap，不放寬認證。

## COMPANION-STARTUP / 2026-10-16 / Companion startup repair

Owner reported placeholder Live2D and the literal OfflineDemoModel NO_SOURCE response to hello. The configured local Groq model and licensed Haru renderer assets exist; the raw siro-gateway path ignores .env.local and SIRO_LIVE2D_DIST unless explicitly exported. User-facing scripts/start and generated user service must invoke the existing configured launch_companion.py entry; explicit scripts/start PID_FILE --demo retains isolated low-level/offline operation. Raw siro-gateway remains a development entry for compatibility and must visibly disclose offline/placeholder state. No greeting hardcode, no change to memory/provenance or provider routing/privacy, no forced asset auto-discovery in create_app, no release selection bypass. Update README/operations to make the configured product entry primary. Verify existing launch/signed-release compatibility, real rendered character and bounded synthetic greeting against the configured provider; back up local DB before normal startup, don't export private history or secrets.

COMPANION-STARTUP 限定診斷補充：正式UI的真工具效果已完成，但model continuation出現HTTPStatusError；隔離同目標兩次200，尚未重現。HTTP transport失敗只記數字status，不記URL、header、prompt或provider body，用於區分request拒絕／速率限制；不放寬重試、不重播工具、不把HTTP錯誤改為成功。

## DESKTOP-VOICE-RECOVERY / 2026-10-16 / authorized delivery

User explicitly requests native desktop pet first, then voice experience and rate-limit solution. Use installed GJS/GTK3/WebKitGTK4.1 with sandbox enabled, exact loopback origin, fixed UI-only native commands and one desktop instance. GNOME Wayland positioning constraints are handled by visibly declared application-only XWayland compatibility, never switching desktop session. Native input shape derives from visible alpha; no screen capture or global pointer tracking. The native view consumes existing index/session/audio handlers via /desktop; control center omits its renderer/audio owner. Optional body-auth presentation field gives connected desktop priority; original clients remain supported. No second Core/database or file/null-origin exception. Haru's missing leg rig remains a separate genuine asset gate; no sliding standing pose represented as walking. Short natural first speech segment preserves original v1 voice and complete text. Rate-limit policy must stay bounded, cancellation-aware and pre-emission-only, preserving completed effects; production composition explicitly grants any additional cloud request budget. Each slice needs actual checks and distinct limitations.

DESKTOP-VOICE-RECOVERY 429契約：FailoverModel新增optional rate_limit_max_wait_seconds=None（舊預設不變）、clock（UTC datetime，用於HTTP-date）、on_retry(request,delay) async。明確啟用時429只重試原provider，Retry-After秒數／HTTP-date，無效缺省用原有限backoff；超過設定上限原錯誤拒絕。任何text/tool intent/finished emission後零retry；最多兩次attempt、cloud_request_budget預設0保留，產品composition明確給1。Groq官方remaining-requests為每日額度，api.groq.com回0不再派送；不猜其他host語意。等待可取消；callback只帶original ModelRequest與安全delay，不含provider body/header/key、不替自己授權或重跑工具。產品以60秒為單次最大等待，不把整日額度或反覆429當成成功。

## D63 — 2026-10-17 / E 槽 WSL 本機接續設定

使用者授權補齊新機環境，並在本聊天明確同意官方 Cubism Web 5-r.5 與 Haru 授權。選擇官方本機 qwen3:4b-instruct／Ollama0.34.3，不建立付費provider或編造key；Ollama只綁loopback且OLLAMA_NO_CLOUD=1。原qwen3:4b真QA只輸出分析並達512上限，保留其安裝不刪；instruct固定digest 0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0，以128輸出上限直接API單次實測6.231秒、3tokens、「您好！」、done stop、thinking0。這只證該合成短問候，並非模型品質整體PASS。此模型沿既有byte guard，以明確本機設定 SIRO_CONTEXT_TOKEN_BUDGET_ENABLED=0 選擇；不變更launcher預設native guard、不新增假token profile或自動降級，byte/取消/權限/本機路由限制保持。桌面installer只保存明確選定的非secret執行路徑／0或1政策，不保存provider或release credentials。

Windows source保留；為減少已量測的DrvFS載入開銷，建立內容hash核對的Ubuntu ext4執行副本與專用venv／cache。副本不是正式signed release，也不自動追蹤Windows未保存或之後變更；重建需再次hash核對，不能悄悄跑舊source。相同未改5秒gate需在選定環境真驗，不修改SQL或SLO。資產、DB、logs、Ollama模型與編譯產物外置於E槽Ubuntu VHD。

原Qwen reference聲線未提供，不能宣稱恢復。先沿既有Kokoro本機fallback，以官方同v1.0 q4模型與voices資產／固定commit及完整摘要備妥，不改語音類別或原聲線程式。UI明示實際路由，真人聽驗與原生推論取消限制分別記錄。Live2D Core、Haru、manifest與聲音／模型weights不進Git；SDK原archive SHA與正式renderer修復保持，build依賴修補另記lock與驗收。

D63 / Ollama 完整性補充：本機真QA顯示達輸出上限仍被標為completed；唯讀確認Ollama adapter忽略done_reason並在stream EOF無條件finished。沿FIX-003既有provider邊界與typed errors，只修Ollama葉節點：length回ProviderOutputTruncated；未知終止、明確未done或stream未見done:true的EOF回ProviderOutputIncomplete。保留已收到文字，取消優先，空content／只有thinking且無工具不能冒稱完成；不以文字、標點或模型名稱猜完整性。nonstream舊atomic fixture省略done／reason、stream舊done:true省略reason維持相容。工具僅在合法完整終止且owned stream cleanup成功後釋出；已見工具意圖後失敗或cleanup錯誤沿原FIX-003註記阻擋failover重送，不改工具授權。先合成RED再修，覆蓋partial、EOF、length、正常stop／tools、取消與cleanup優先、真合成HTTP整合持久狀態。Core、Policy、schema、原tests、512上限及provider retry政策保持；換instruct模型與真品質另驗，不將adapter修復當模型理解能力完成。

D63 / 原錯誤分類測試預期修正：已審核授權只改test_model_protocol_recovery.py的test_partial_output_survives_protocol_failure_without_retry同一斷言處。原工具意圖後壞JSON／Unicode兩例要求保留tool_request，與本次「完整成功後才釋出工具」衝突；保留text的一個partial，工具改零chunk，另驗原_TOOL_INTENT_EMITTED註記。ProviderResponseInvalid型別、無payload/context/cause洩漏、零fallback、closed原斷言全部保持；不依缺done欄位造production特例，不修改其他舊測試。原／新hash與兩個反例須記錄，原錯誤分類用途不變；以上「原tests保持」僅有本段明列的已批准例外。

## D64 — 2026-10-17 / WSL 桌寵實際互動與音訊修復

使用者真實回報麥克風不可用、語音無法播放、對話遮住角色、不能縮放、需點移動才可拖，以及長回答無法停止。沿同一桌寵／既有語音與取消契約修復，不以D63合成短問候／file-level WAV當真實播放已驗。每一子項先反例再局部修復，真裝置／合成／人工證據分開，不重新編造全產品DONE。

桌寵維持一個WebView／session／renderer／audio owner；開對話採側邊布局，角色本體可拖動且保留點擊交互，縮放限螢幕工作區且不縮小對話文字。保留loopback、短效session、origin、WebKit sandbox及相機拒絕；麥克風僅明確使用者操作啟用，顯示狀態／一鍵關閉，OS權限拒絕要可理解，不默默重試或自動錄音。

本機無STT設定是確定缺口。新增可明確選擇的CPU faster-whisper本機SpeechToText adapter，重用現有transcription endpoint；模型固定來源／revision／license，SDK與lock核實後才加入。只接受已存在的本機模型，執行期local_files_only／offline，不自動下載、無cloud fallback／key、無原音持久化；有界WAV／30秒輸入、單一可取消短生命worker、timeout後terminate／kill／join，不把native推論直接放Core loop。未配置時維持disabled，雲端既有路由保持。新增明確本機設定，不改既有預設privacy／kill switch。

停止必須取消錄音／尚未提交的轉錄、前景turn、LLM串流與播放器；late output不能復活。現有output上限與未完成裁決保持，先定位長文與取消根因，再調必要本機簡潔設定，不能單純放大token上限或硬切文字假完成。語音owner、stop、嘴型與實際播放時計保持，不能兩個視窗一起發聲。安裝的Pulse/GStreamer診斷工具不能取代真WebKit播放證據；Windows麥克風實際音量與真人聽感需使用者確認。

D64 實作收斂：HTTP opening／body read都race同一取消token，回收owned task／response。UI已dispatch的POST保留返回turn_id以便取消，client-only onDispatch/onRejected在fetch前剝除；verified401重認證不能重新送出已停請求。停止期間禁新提交，只有canonical snapshot非active或已知terminal且舊POST已settled才解除；cancelling ACK不是已停止。5秒deadline過後abort owned waits，保留未確認fence、無自動重送，late stream不得發聲／清掉新turn。舊音訊fragment fixture接入同一真factory，區分service與TTS status，下一turn加入明確新submit意圖；限流fixture改驗重試notice撤除而保留新停止狀態，原語音／零重播斷言保持。共用Node harness改stdin避Linux單argv128KiB，不縮頁面或測試。原生GI audio/video唯讀properties修正；WebsitePolicies.ALLOW只在既有loopback WebView，audio-only許可仍逐次確認。插件缺件與PyAV16.1相容pin均有真反例／官方來源。

## D65 — 2026-10-17 / T15 聲音品質試聽子任務

使用者真人回報 D64 備用 Kokoro 聲音機械、音色不喜歡且破碎，補充希望動漫感、可愛活潑。D64 的功能及停止驗證保留，聲音品質不能列 DONE。先檢查已知合成音訊的削波／波形與分段，製作本機短試聽，讓使用者選角色聲；不把提高音高、僅換音量或自動數值檢查當自然度通過。

試聽採官方 Qwen3-TTS-12Hz-1.7B-VoiceDesign（Apache-2.0），固定 revision 5ecdb67327fd37bb2e042aab12ff7391903235d3，官方 qwen-tts 0.1.1／Transformers4.57.3 與 PyTorch2.8.0 CUDA12.8，獨立 E 槽 WSL 環境及模型目錄，保存來源／hash與實際 freeze。只用合成台詞，不錄真人、不模仿指定真人、不外送私人對話；下載與推論分離。先產元氣／甜柔／俏皮三個短樣本，檢查有限波形／留 headroom／結尾與生成上限。未經使用者聽選前不宣稱主觀品質通過、不替換正在使用的聲線／資料庫。正式接入仍須現有取消／過期輸出／單一 audio owner 驗收，不能以單檔試聽取代。

## D66 — 2026-10-17 / T15 固定使用者選定 B 角色聲

使用者選 B（甜柔、親切），授權接入既有對話朗讀。以 B 的原始合成音檔及對應台詞建立固定本機 reference，沿官方 Voice Design then Clone／既有 QwenReferenceTTS worker，以官方0.6B Base及獨立 E 槽 WSL SDK環境執行。不可把舊硬編碼 reference_text 套到新音檔，或把備用 Kokoro 路由仍標成 B。

新增顯式 SIRO_QWEN_VOICE_PROFILE 本機 JSON（version／voice_id／reference_wav／reference_text），有界大小、嚴格欄位／安全 ID／絕對既存 WAV／非空有界台詞；無配置維持原分支，顯式配置錯誤或缺資產則拒啟動，不靜默換音色。cache 依 voice_id 分流且仍綁原 reference／text／model／SDK指紋。選定 profile 無論 runtime profile 均啟用既有可取消 owned worker；Gateway disconnect／停止、shutdown、過期輸出與唯一播放器需重驗。模型僅固定官方已驗 hash 本機素材，worker local-files-only／offline。試聽 B 的人工選擇不是新文字 clone 品質、播放延遲或硬體 SLO 通過的證明；必須記錄新合成及實際播放結果。

## D67 — 2026-10-17 / T08 一般對話長度

D63 已將 `done_reason=length` 判為未完成，保留 partial 並禁止自動重送；D64 已驗證前景停止及晚到輸出隔離。程式檢查發現 SIRO 的人格提示僅籠統要求簡潔，缺少日常短答長度與明確展開條件。一般聊天現在預設直接回答 1–3 句，通常不超過 120 個中文字，省略無助回答的背景、例子與重述；只有使用者要求詳解或任務需要時才展開，答完停止，不填字、不重複、不自行宣布續寫。

保持現有 512 輸出 token 硬上限、`ProviderOutputTruncated`／UI 未完成狀態、partial 保留、停止及重送政策；不增加上限、不硬截文字冒稱完成、不建立自動續寫或第二次模型呼叫。提示只影響回答風格，真實生成仍需使用者體驗驗收。依據 T08 Persona prompt，以合成身分驗提示傳遞與既有取消／截斷回歸。

## D68 — 2026-10-18 / T12 桌寵透明命中分析不落盤影像

續讀 c1727e5／bd63f28 發現 `updateShape` 的診斷由少量角色圖改為每三次 snapshot 保存 pet.png／chat.png，且透明命中分析仍把完整 WebView 畫面寫入暫存 PNG。診斷目錄不等於允許保存私人對話；依 SECURITY_PRIVACY §4，改為只在記憶體把自有 WebView 的 Cairo snapshot 轉為 GdkPixbuf，再沿既有 inputMask 計算命中區，不建立影像暫存或診斷截圖。SIRO_DESKTOP_REPORT_DIR 保留不含對話內容的 native-state.json 與固定錯誤狀態。

沿已安裝 GTK3 的 Gdk.pixbuf_get_from_surface，不新增依賴；以實際 GI 合成像素比較原 PNG 路徑及新記憶體路徑的命中結果。production updateShape 的動態回歸需驗證聊天開關／非同步交錯、無報告模式、長時間取樣、失敗及關閉時零影像寫入。保留縮放／側欄／拖曳／麥克風／IME／原生沙箱與唯一 owner；B 聲線、本機模型／Whisper、資料與 HTTP/MQTT 設備路徑不變。舊影像不讀取、不自動刪除；本卡不把原生 WSL 真人按鍵或新聲線品質標成已驗。

## D69 — 2026-10-18 / T10-UI-01 記憶搜尋入口

依使用者要求檢查 T／RT 後續作，RT-001–015 已各有 scoped DONE，不重開歷史能力；選 T10-UI-01 未完成的記憶搜尋切片。重用 authenticated GET /v1/memories 的既有 query／limit=100，由 owner 提交搜尋或清除，不新增 Core、索引、DB、provider 或外送路由。搜尋字只留目前頁面記憶體，不寫 hash／localStorage；明示最多100筆，零結果不等於沒有記憶。沿既有來源、更正／刪除入口，變更後用目前條件重新查詢。

前端新增有界、可取消的搜尋 request 與 latest-query／connection fence；新查詢、斷線、關頁撤過時結果，失敗不保留可誤操作的舊卡。結果以 textContent 呈現。新增功能後驗實際頁面函式、API／SQLite、原前端與記憶／取消相容；真人 B 聲線、WSLg實體輸入、ESP32、長期soak與發布gate不由此卡代證。先前 D68 桌寵隱私修復留為獨立diff／證據，不擴張本卡。

## D70 — 2026-10-18 / T10-UI-01 單任務詳情

沿既有hash導航新增#/tasks/<canonical UUID>，只讀目前session的validated bounded list snapshot，無新HTTP／schema／owner。詳情只呈現所選任務及其原控制，建立表單與其他任務hidden＋inert；返回清單／瀏覽器歷史不觸發GET/POST或重建renderer／audio。直接開啟／reload先顯示需手動查詢；未在目前快照中的ID不視為刪除、不讀其他session、不直接依URL執行動作。失效連線／未知結果清除舊詳情並沿原readback gate。

既有renderGoalTasks與changeGoalTask為唯一內容／授權callback，詳情不複製批准邏輯或新增poller。保持所有先前未提交修改及D69搜尋。本卡新增T10-UI-01-DETAIL子切片是原計畫拆分，不重排RT或擴權；原T10-UI-01整體PARTIAL保持。

## D71 — 2026-10-18 / T10-UI-01 設定與權限用語

只把既有cloud／tools／microphone snapshot翻成「雲端功能／電腦與工具操作／麥克風輸入」及中文狀態與下一操作title，未知key仍textContent照原key呈現，不猜新增能力。permissions與computer共用同一份既有authorization_mode說明；模式不變、沒有新增切換功能。原PUT key／enabled反轉／session／reload／取消政策完全保持，不借用語卡擴cloud封鎖或權限功能。這是既有T10計畫的文字／狀態呈現切片，整體UI與真平台gate保持。

## D72 — 2026-10-18 / T10-UI-01 鍵盤略過導覽

在既有單HTML入口首位放標準anchor，focus時才顯示；activation preventDefault，直接focus目前非hidden的page heading，缺heading則focus既有main landmark。避免用showPage或location.hash作焦點跳轉，保留task detail／draft／單一socket與callback。這是原可及性計畫的有界keyboard bypass切片，不取代對比、窄窗、screen reader與真人驗收；無新router／runtime／權限。

## D73 — 2026-10-18 / T10-UI-01 窄窗reflow只修實測缺口

真Chrome量測production HTML於320／375／414／768與200%等效寬度，九頁＋detail預設內容無水平溢出。html/body overflow-x:clip會把溢出裁掉而非捲動，故以元素邊界自動檢查取代目視。唯一缺陷是權限頁由後端key決定標籤的開關按鈕受全域nowrap限制而被裁；只對`#switches button`允許換行，不改全域button（避免非換行flex列如送出鈕被壓縮），不改JS、API、key或授權。新增瀏覽器回歸test_frontend_reflow.py固定此檢查。對比、讀屏、真人流程與真平台gate保持。

## D74 — 2026-10-18 / T10-UI-01 整合：對比、焦點、狀態回饋與重啟重連

使用者要求整張T10一次完成。只修實測缺口，全在static/index.html。對比：文字輸入框外框採新token `--field-line`（≥3:1），不改其他邊線；角色stage底色與SIRO renderer深色背景一致，標語改淺色，避免真Live2D上不可讀。鍵盤：renderer iframe只有canvas，移出Tab順序；scroll-padding避免焦點落在sticky工具列下。

狀態回饋：kill switch PUT改為處理中鎖定、只有確認2xx才reload，失敗明示「可能尚未套用、沒有自動重送」；key／body／API不變。記憶更正／刪除的處理中與錯誤改顯示在記憶頁狀態列並防連點，不改endpoint或確認對話框。

重連：伺服器以1008「invalid session token」拒絕控制WS時，前端原本保留快取token直到本地renewAt（約5分鐘），導致main重啟後已開頁面無法重連。比照D34既有HTTP「僅確切pre-accept拒絕可換一次token」規則，只在認證完成前收到這個確切reason時丟掉該token；其他關閉原因不換token，任何已送出的工作仍不重送。renderer自行每次重取session，不受影響。新增瀏覽器a11y、狀態回饋單元測試與真main整合腳本；人工項目（真人、讀屏、WSLg、真聲音／模型、跨機）保留PARTIAL。

## D75 — 2026-10-18 / T10-UI-01 真人驗收後修正：取消卡片、短視窗導覽、雲端記憶回答

使用者真人驗收列出三個優先問題。修正只針對已重現或已定位的缺口，不改 API、wire、DB、授權或隱私過濾。

取消：run 以非完成狀態結束時，後端不會再送 `tool_result`，這是既有的 terminal fence。前端改成依 stream_id 把該 run 仍在執行中的卡片改成明確狀態：cancelled 顯示「已停止」；failed 等其他狀態顯示「未完成、請確認實際狀態」，不假稱已取消。使用者看到的「刷新後舊輸出」在隔離環境的目前程式碼上沒有重現，而實測時的後端是 10/17 啟動、尚未重啟的舊程式碼，因此列為待重測，不宣稱已修。

導覽：sticky 側邊欄固定 100dvh 且不能捲動，導致 200% 縮放時下方項目永遠點不到。改為側邊欄可垂直捲動；REFLOW 原本只量水平溢出，新增短視窗導覽可達測試。

記憶：維持 D32／記憶寫入決策，cloud route 不會取得 local-only 記憶。原 NO_SOURCE 文字要求模型說「不知道」，與另一處雲端說明衝突，真實模型因此回答「沒有記錄」。NO_SOURCE 改為依路由說明：雲端說明看不到本機記憶並指向記憶頁；本機說明這次沒找到相關記憶。兩者都禁止宣稱沒有任何記憶。只送邊界說明，不含記憶內容或筆數。`assemble_prompt` 新增 keyword-only `cloud_route=False`，相容於既有呼叫。

另外修正上一輪回歸：T10 的跳過連結綁定與記憶搜尋區塊落在既有測試擷取的程式片段範圍內，造成 3 個測試失敗。只搬移程式位置，不改行為，也不改測試。

## D79 — 2026-10-20 / 摸頭、戳、拎走讓 SIRO 知道並偶爾回一句

使用者在決策卡選「告訴 SIRO」：互動送進 Core，她可能說一句回應，會多跑本機模型。決定：renderer 的動畫照舊回應每次觸碰；Core 一律記住近期觸碰給下一輪對話，說話則刻意稀少（間隔、同種冷卻、每日上限、忙碌時不說），避免變成碎念或蓋過正在播放的回覆，也避免拖慢本機 TTS／Whisper。慢於 6 秒的模型句子不如不用，所以改用固定短句。不加安靜時段：觸碰是使用者本人當下的動作，不是主動社交。不經 agent run／記憶寫入，觸碰不是使用者發言。契約見 CONTRACTS D79。

桌寵 GPU（WSL）：WebKit 沙盒無法對 web 行程開放 /dev/dxg，桌寵在 CPU（llvmpipe）上渲染而卡頓。經 owner 決定，WSL 下 `scripts/start-desktop` 在 /dev/dri 可讀且有 /dev/dxg 時改用 Mesa D3D12 並關閉 WebKit 沙盒（`SIRO_DESKTOP_GPU`，host.js 僅在此路徑允許無沙盒）；host 仍只載入 loopback /desktop。`SIRO_DESKTOP_GPU=0` 可回到沙盒＋CPU。

## D76 — MEM-01 / 可撤銷記憶衍生關係（2026-10-20）

沿用既有memories/revisions/FTS與memory_derivations；revision明確表示parent的被採用版本。
新增schema16：edge source_hash、typed child生成metadata、source event撤銷tombstone。
Snapshot是typed且有界的本機資料，綁scope、parent revision及來源內容/分類hash、時間、
生成版本、policy revision與route；不授權寫入。adopt在同一SQLite寫入交易重驗，
來源更正/刪除/撤銷/過期/降為local-only時拒絕晚到結果且零部分寫入。
correct使既有descendants superseded並移除FTS，保留revisions；delete仍標deleted。
source revoke是不可逆的來源停用tombstone，不等於原文physical purge；原資料政策保持。
新producer未啟用，Gateway未改。schema16禁止直接用舊程式操作新derived資料，
release actual-schema gate不放寬；停producer後回退需相容版本，不還原舊私人DB。

## D77 — MEM-02 / 有來源的上下文選取與dispatch fence（2026-10-20）

有界canonical引用補充：不再增加同義指令，以最近最多4則user/assistant的原文資料投影
補足說話者／相對native index／hash，長則前後各256字且明示partial／excerpt。
保留完整原生對話，無語意分類、批准、事實升格或memory寫入。源於格式對照對取消情境的
診斷線索，不以小樣本命中證明泛化；固定30case、原標準與正文審閱仍須完成。

對話表示補充：native模式不輸出「近期對話none」與空User欄位；legacy模式收到canonical
recent_messages仍須保留原role／文字。Context指引由assemble_prompt獨立置於來源資料之前，
render_context只提供原V1 JSON框架。無新model port、權限或executor；工具評測也沿用assembler。
本補充與驗收一起補記；本輪CONTRACTS與認領已先記錄，未宣稱D77補充在實作之前完成。

後續來源角色補充：在既有snapshot新增optional source_events（UUID/type）原子metadata，
以既有envelope hash＋metadata重驗維持binding。無新schema、無按文字猜來源、無owner真實身份
或工具成功推論；缺欄位的歷史snapshot只保留未知。這是context data的出處說明，非授權機制。

不重造RT010/011。語境記憶檢索採有界Unicode詞／中文片段與最近user topic回退；
相關度只是查詢線索，不把指代猜測當已確認事實。明確新話題不自動帶入上一話題。
新typed packet分開owner statement、assistant statement、runtime observation、source-backed memory，
所有資料不授權；保留native messages及pending tool pairs，current request與system/goals不剪裁。
舊recall的all-terms語意保持；新增context retrieval用OR候選並仍先驗scope/privacy/時間/lineage。
cloud route即使legacy caller省略memory route也不送local-only記憶或短期訊息。
本次引用來源使用MEM01 snapshot，在ConversationEngine真正呼叫model前再次驗證；
工具continuation從owned packet取來源綁定，過期結果報失敗，不重播工具、不自動重試模型。
模型理解分數另由固定合成情境實測；capture通過不是27/30語義gate通過。

## MEM-03-C：候選持久審閱與原子採用（2026-10-20）

沿既有Memory candidate／revision／FTS新增schema17 review metadata與無原文action ledger。
source gate只授權讀，寫入另需既有Policy的序列化lease；取消等待交易結束才釋放lease。
原子source重驗＋revision CAS＋命令hash readback，未知不盲重送，編輯以新owner來源替換。
詳[memory-evolution/MEM-03-C-CONTRACT.md](memory-evolution/MEM-03-C-CONTRACT.md)。
正式Policy adapter／UI未接，MEM02與主MEM03 gate保留，release schema上限不放寬。

## D80 — CONSOLE-REDESIGN / 控制台只留對話與監控、記憶自我整理、主線／子線（2026-10-29）

使用者2026-10-29明確要求：任務／記憶／設定等獨立頁面「缺乏必要與實用性」，藏起來不算解決，
以Hermes Agent為參照（無此類頁面）。本條**取代**`EXPERIENCE.md`2026-10-15「對話、任務、記憶、能力
與設定須有獨立可到達畫面」及D69–D75中以獨立頁為前提的部分。新產品入口只有「對話」與唯讀「監控」；
記憶、任務、技能批准改在對話中以卡片處理，kill switch保留（安全機制）。記憶改為核心／檔案兩層＋
寫入閘門＋背景整理，不按時間硬刪；背景工作移出主線成子線，主線只收摘要。完整依據、來源與分階段：
[collaboration/CONSOLE-REDESIGN-PLAN.md](collaboration/CONSOLE-REDESIGN-PLAN.md)。
`docs/evidence/`下的歷史腳本對應舊介面，封存不改；`tests/integration/test_frontend_*`於P4移除頁面時同步處理。

## D81 / 2026-10-31 / 依任務選擇對話模型

主人同時設定了本機 `qwen3:4b` 與 Groq，但 Gateway 在 `SIRO_OLLAMA_MODEL` 有值時把整個 companion 固定成那一個本機模型，`local_only`，Groq 與已登入的 `claude` CLI 都不會接到推理。FailoverModel 仍只做 0 或 1 次額外雲端嘗試，不是依任務換提供者。

不改預設。`SIRO_MODEL_ROUTER=0` 維持 Ollama 優先、其次才是 OpenAI 相容雲端、否則離線示範，FailoverModel 的兩次上限也不動。`SIRO_MODEL_ROUTER=1` 且至少兩個提供者（或只有 Claude）才建立 ModelRouter。分類用規則而不是再叫一次本機模型：8GB 顯示卡已同時跑 4B 與語音，分類再佔一次 GPU 會拖慢閒聊，也難以為預算寫穩定測試。`local_only`、輸出上限 512 token 以內的內部短呼叫、像密碼的內容、以及短閒聊留在本機；寫程式、規劃、工具續答與長題目在 `cloud_allowed` 且雲端開關開著時走 Claude、Groq、本機。沒有本機模型時，像密碼的內容不改送雲端。

Claude 次數以滾動 5 小時窗口計，預設 10 次，存在資料目錄 `claude-budget.json`，重開機不歸零。用完、紀錄讀不到或 CLI 限流就改走下一家，並在 `routes.model_actual`、`model_notice`、`claude_available_at` 與 `assistant_route_notice` 告訴主人何時可以再用。提示的隱私跟這一輪走：閒聊維持 `local_only`，推理才是 `cloud_allowed`，所以本機限定的記憶不會跟著推理送出；兩邊的近期對話也不會混在同一條隱私紀錄裡。這是既有分軌，不是新的外送許可。

不改電腦控制路徑。`claude.ask` 仍是工具，不是這次的對話腦。回退是把 `SIRO_MODEL_ROUTER` 設回 0。

## D82 / 2026-12-08 / L6 遠端入口：閘道仍只綁 loopback，代理進來的請求要登入

計劃書 L6 要從手機開網頁、用 Telegram 聊天。閘道維持只綁 `127.0.0.1`，由 `tailscale serve` 轉送（不開 Funnel、不開公網）。帶轉送標頭或 tailnet Host 的請求視為遠端：沒設 `SIRO_REMOTE_PASSWORD`＋`SIRO_REMOTE_ORIGINS` 時一律 403；設定後要先密碼登入，拿到 HttpOnly／Secure／SameSite=Strict cookie，才能看頁面、API 與 WS。本機 loopback 的既有信任不變。Telegram 轉接是獨立程序、閘道的普通客戶端，只認允許清單內的私訊 chat id，不碰 Core。交接與驗收狀態：[collaboration/L6-remote-access.md](collaboration/L6-remote-access.md)。

## D83 / 2026-12-09 / 筆電以 Claude CLI 為主腦（`SIRO_CHAT_ROUTE=claude`）

主人回報筆電上的 SIRO「只會聊天」。實查（2026-12-09）：線上 `routes.model=cloud:router`（沒有本機 provider），
一般請求被分類成閒聊、由 Groq `gpt-oss-20b` 回答；`brain.task` 在工具清單且可用，但 `last_run=null`，從沒被叫過；
Claude 只在寫程式／規劃字樣時才排入。`SIRO_BRAIN_CHAT=claude` 不能拿來當主腦：那條路徑以 `--tools ""`、
`--max-turns 1` 只產生文字，並丟掉 `request.tools`，開了反而完全不會叫工具。

決定：router 新增 `SIRO_CHAT_ROUTE=claude`，一般請求走既有的 Claude 優先鏈（Claude→Gemini→Groq→本機），
Claude 透過既有 JSON 工具協定呼叫 SIRO 工具，仍由 Policy／orchestrator 執行。敏感、空白與內部短呼叫維持本機。
`ClaudeCliModel` 系統提示刪掉「不要修改檔案」（CLI 本身沒有工具，這句只會讓主腦拒絕主人要求並反問），
改為有工具時直接用工具、需要寫檔或多步驟時用 `brain.task`。`laptop.env` 設 `SIRO_CHAT_ROUTE=claude`、
額度放寬到 5 小時 120 次／每日 400 次（實測每輪約 2 次）。預設值（`local`）與其他主機不變。
回退：`SIRO_CHAT_ROUTE=local` 或 `groq`。代價：每輪多一次 Claude CLI 冷啟動（實測閒聊整輪約 2–3 秒）。

## D84 / 2026-12-09 / 筆電給 SIRO 完整 root（主人決定）

主人 2026-12-09 明確表示：「我就是要給全部電腦權限，這台電腦是給 siro 用的。」`siro` 帳號已是 `(ALL) NOPASSWD: ALL`，
大腦以 `--dangerously-skip-permissions` 執行。但實測 sudo 仍有兩道關卡：`computer.execute` 寫死拒絕 `sudo`／`doas`／`pkexec`，
以及 `siro-gateway.service` 的 `NoNewPrivileges=true` 讓 gateway 與所有子程序（含大腦的 Bash）無法提權。

決定：新增 `SIRO_PRIVILEGED_EXEC`（預設 0，只有 `laptop.env` 設 1）。開啟時 `computer.execute` 允許 `sudo`，並一律補上 `-n`，
不會停在密碼提示；`doas`／`pkexec` 仍拒絕。單元模板不改；專用主機以 drop-in `config/remote/siro-gateway-privileged.conf`
（`NoNewPrivileges=false`、`PrivateTmp=false`）解除；使用者服務的 `PrivateTmp=true` 會建立只映射 siro uid 的 user namespace，setuid 因此失效（線上實測 `sudo must be owned by uid 0`）。其他主機與預設行為不變。回退：設 `SIRO_PRIVILEGED_EXEC=0` 並移除 drop-in。

同批修 `siro-deploy`：部署前先停 `siro-gateway.service` 才備份（服務占用資料目錄會回 `data_in_use`），準備階段任何失敗都把舊版
服務啟回來；沒有 cargo 時，只有在 git 證明 `runtime/`、`Cargo.toml`、`Cargo.lock`、`rust-toolchain.toml` 沒變的情況下，
才沿用目前 release 的 `siro-runtime`。

## D85 / 2026-12-09 / 筆電主腦改為常駐 Claude session（`SIRO_CLAUDE_RESIDENT=1`）

主人回報 SIRO「想太久」、而且「沒有 session，沒辦法連續工作」。實查：D83 的主腦每一次模型呼叫都重開 `claude -p`
（`--tools ""`、`--no-session-persistence`），每次 3–5 秒冷啟動、整段對話重送；每個 SIRO 工具步驟至少兩次呼叫；
多步驟工作再交給 `brain.task`（另一支 Claude、另一個 session），線上實測 227.7 秒才一次回報，聊天端與大腦也互不共享脈絡。
另外，含任務動詞的句子會先多一次一次性 Claude 呼叫判斷是否交給規劃子線（約 2.7 秒），判定後工作又離開主對話。

決定（主人選方案 B）：新增 `ResidentClaudeModel`。一支常駐 `claude -p --input-format stream-json --output-format stream-json`
在大腦工作區執行，使用 Claude 自己的工具（Bash、檔案、網路；權限沿用大腦：`SIRO_BRAIN_SKIP_PERMISSIONS`），
session id 存在 `data/claude-resident.json`，重開後 `--resume` 接續；人格（系統提示穩定段，去掉 SIRO 工具目錄）固定在啟動參數，
每輪只送 `<siro_context>`（時間、記憶、情緒）加主人的話，文字即時串流。只有主對話（`ModelRequest.conversation_id`，
由 `ConversationEngine` 設定）進常駐 session；記憶、提醒、分類等旁路請求仍走一次性 CLI。常駐模式下停用工具預判與自動規劃，
回合逾時預設 900 秒（`SIRO_TURN_TIMEOUT_SECONDS`）。取消或呼叫端放棄時送 interrupt 控制訊息，session 保留。
關閉背景工作（`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`）與未指定的 MCP（`--strict-mcp-config`），每輪在工作做完時結束。

代價：主對話不再經 SIRO 的工具提案／核准與工具紀錄（在 D84 已給完整權限的筆電上由主人接受）；SIRO 專屬的可見瀏覽器
（`browser.*`）與畫面操控工具在常駐模式下不提供，之後以 MCP 橋接補回。Claude 失敗或額度用完時 router 照舊退到 Gemini／Groq／本機。
回退：`SIRO_CLAUDE_RESIDENT=0`（回到 D83 一次性路徑）。只有 `laptop.env` 開啟。


## D86 / 2026-12-10 / 對話超過位元組上限時丟最舊的回合，不再整輪失敗

背景：筆電主腦（D85）回覆常有 500–700 字。閘道每輪帶最近 48 則對話（`summary_enabled` 時），48 則中文回覆即超過
`SIRO_CONTEXT_MAX_BYTES` 預設 65536；擷取式摘要只縮短超過 1024 字的回覆，縮不下來，之後每一輪都在送出模型前以
`ContextBudgetExceeded` 失敗（2026-12-10 00:59 起線上 5 輪連續失敗，前端顯示「這次回覆未完成」），直到重開閘道。

決定：`ContextBudgetModel` 在摘要後仍超過上限時，從最舊的「先前回合」開始整段丟棄（每次切在一則 user 訊息之前，
工具呼叫與結果整組保留），直到放得下為止；所有 system 訊息與本輪（帶本次 prompt 的最後一則 user 訊息及其後所有訊息）
一律保留。只有這些也放不下時才照舊以 `ContextBudgetExceeded` 失敗。丟棄時記 WARNING 並累計 `trimmed_requests`。
修訂 D27（RT-011「Prompt/messages are untouched」）：歷史本來就是最近 48／12 則的視窗，這裡只是把視窗再縮短；
目標、本輪與未完成的工具配對仍不動。完整紀錄仍在 journal。

只在 `summary_enabled`（`SIRO_CONTEXT_SUMMARY_ENABLED`，預設開）時生效；關閉摘要即回到原本的嚴格失敗。
常駐主腦本身記得整段對話，丟掉的歷史只影響後備 provider 與全新 session 的開場摘錄。

## D87 / 2026-12-10 / 主腦把慢工作派給背景大腦；kiosk 背景工作站儀表板只觀察

背景：常駐主腦（D85）只有一個 CLI 程序、一次一輪。2026-12-10 06:40 主人交辦的工作讓主腦自己做了 9 分鐘，期間不能回話；
06:49 主人問進度，新訊息把正在做的那輪中斷（`superseded`），工作白做。主腦叫前景 subagent 一樣要等它做完；背景 subagent
則因 `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`（輪結束後沒人讀它的輸出）被刻意關掉。

決定：
- 常駐主腦提示詞要求：預計超過約 30 秒的工作用 Bash `curl` 本機 `POST /v1/brain/task` 交給既有的背景大腦（`BrainRunner`，
  獨立的一次性 `claude -p`），一句話告訴主人已交出就結束本輪；幾秒內的事照舊自己做。回 `busy` 才自己做。
- `brain.task` 改為排隊：同時最多 3 件（執行中＋等待），回 `started`／`queued`，滿了才 `busy`。背景結果照舊由
  `share_self_note` 主動告訴主人，並以 `<background_results>` 在主腦下一輪開頭交給它（最多留 5 則，只交一次）。
- 背景大腦改 `--output-format stream-json --verbose` 逐行讀；最後的 `result` 事件與原本 json 輸出欄位相同，解析不變。
- 新增 `siro.brain.telemetry`：從兩個大腦的 stream-json 事件記錄工具呼叫的開始／結束（指令、檔案、網址，祕密遮罩，
  單行 160 字），加上 `claude -p` 程序底下的程序樹與 CPU／記憶體。只放在記憶體、**從不送進任何模型**，所有記錄方法吞掉
  自己的錯誤，不會影響回合。`GET /v1/brain/workstation` 僅限 loopback、唯讀。
- `/kiosk` 加 `workstation.js`／`workstation.css`：角色後方的 HUD（z-index 0、`pointer-events: none`），每 1.5 秒輪詢，
  頁面隱藏時暫停，F9 切換顯示，`prefers-reduced-motion` 關動畫。一般桌寵 `/desktop` 不受影響。

代價：背景大腦看不到主腦的對話，只靠主腦寫的交代（≤2000 字）；兩個程序同時跑會多用額度。

## D88 / 2026-12-10 / 主腦只派工（以 CLI 參數強制）；背景大腦 3 個並行；前端被取代的回覆不再卡住畫面

背景：v0.1.6（D87）上線後，主腦仍依「幾秒內的事自己做」自己跑短指令；主人要求不論多小的事都交給背景，主腦永遠保持能對話。
另外主人回報回覆有送出但畫面看不到：伺服器在被取代時先送新回合的 `turn_started`，再送舊回覆的 `assistant_terminal`；
`pet.js` 的 foreground 過濾在 `turn_started` 就把舊 stream 標成 retired，之後丟掉它的 terminal，`openStream` 永遠不清，
後續每則回覆都被 `parkedAside` 暫存不顯示，直到重新整理頁面（14:49、16:41 各發生一次）。

決定：
- `SIRO_RESIDENT_DISPATCH_ONLY`（預設 1）：常駐主腦改用 `--permission-mode default --tools Bash --allowedTools`
  只放行 `curl -s http://127.0.0.1:$PORT/v1/brain/task` 與 `/status` 兩個前綴；`-p` 無法詢問，其他指令一律被拒，
  也沒有檔案、網路、subagent、排程工具（2.1.339 實測：`ls /` 被拒、status curl 成功）。工作目錄內的唯讀指令仍可能被
  CLI 自動放行。設 0 退回 D85 的完整權限。提示詞改成所有需要動手的事都派工；問進度時 curl status。
- 背景大腦 `SIRO_BRAIN_WORKERS`（預設 3，上限 6）個 `BrainRunner` 並行，各自有 `.session`／`.session-N` 與儀表板列
  （`worker`、`worker2`…）；排隊上限 10；主人回答 NEEDS_OWNER 問題時交回提問的那個 worker。`/v1/brain/status`
  多 `workers` 與 `tasks`（內容、queued／running、經過秒數）。heartbeat 與 chat route 仍用第 0 個。
- `pet.js`：舊回覆的 terminal 被 foreground 過濾擋下時，若它是 `openStream` 仍收尾並放出暫存的回覆；重新連線
  （snapshot）也清掉卡住的 `openStream`。
- kiosk HUD：聊天視窗開著時兩欄都移到左側；背景大腦依名稱列出（背景1/2/3），顯示排隊數。
