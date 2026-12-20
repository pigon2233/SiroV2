# ASTRA-DUPLEX / T16

2026-12-20 Asia/Taipei，Astra，`feat/astra-opt`，`/var/tmp/siro-astra-opt`，
base `c405f72b7850dde6e2bff1b7842868b30f72adce`。依使用者指示以 `/srv/siro.git`
為準，封存 GitHub 不查不寫。PARTIAL，LOCAL_ONLY / NOT PUSHED。

範圍：`rust/siro-os/src/{audio,api,ui}.rs`、`rust/siro-os/src/audio/duplex.rs`、
本交接、CLAIMS 暫列、STATUS、DECISIONS 本項與隔離 runtime。以既有 API 驗收
思考中可收音、耳機與回音消除模式、插話停止播放及舊音隔離、失效降級、手動與靜音優先。
不得使用真實桌面、真人錄音、正式服務或更動帳號設定。未經真人喇叭測試不得宣稱全雙工驗收完成。

加項：`src/siro/services/presentation/{gateway,integrated}.py`、
`src/siro/adapters/models/{pups,pups_assist}.py`、`tests/unit/test_pups_{adapter,assist}.py`。
修正語音路由標示以便只在本機辨識時預覽，處理取消後的推論交接；依使用者指示
加選配限額 Claude 協作，驗證本機優先、隱私、取消、額度及失效行為，不呼叫真實付費服務。
GSV 中斷延伸認領：`src/siro/services/presentation/routes_audio.py`、
`src/siro/services/audio/gsv_tts.py`、`tests/unit/test_gsv_tts.py`。
另認領 `src/siro/adapters/models/claude_cli.py` 的一次性 CLI 取消與回收，不更動權限、帳密或常駐服務。

## 交付與切換

- `63e84e6d1ef9aa343095ab7c5141c7aeb29b2255`：Rust 殼、GSV、Pups 取消與測試。
  `SIRO_VOICE_DUPLEX=off` 為預設；`headphones` 僅用於確認隔音的耳機；外放用 `aec`。
  自動收音須已連線且允許使用麥克風。僅在 PipeWire 配對可用時允許 AEC 模式播放中收音；
  未配對時播放與尾音期間抑制收音。保留 PCI 優先，沒有安裝全域模組。
  要求 20 ms 的 PipeWire 緩衝、150 ms 起音判斷、300 ms 前置、800 ms 收尾皆為設定值，
  不是端到端量測。長句 2.4 秒後僅本機 Whisper 可預覽一次，不用預覽啟動推論或執行工具。
  短附和可恢復同一個已暫停的播放器，不能恢復尚未播出就取消的合成。
  合成中的 GSV 若斷線會回收 worker，下次可能需要冷啟動。只取消排隊請求不會回收別人的 worker。
  本機推論取消後下一輪最多等 1 秒讓出 worker。已預熱成功的靜態前綴在取消時保留原期限。
- `6558ac67325f774a15a1f49ef243bad1c033cd79`：Gateway、單題 Claude 協作、CLI 取消與測試；
  同步修正雲端優先 STT 路由標示，避免誤送預覽。沿用原 API，未改 schema。
  在既有 [Qwen4 35B A3B PTQ1_S 設定](ASTRA-PUPS-LATENCY.md) 上選用
  `SIRO_RUNTIME_PROFILE=candidate`、`SIRO_PUPS_ENABLED=1`、`SIRO_PUPS_CLAUDE_ASSIST=1`、
  `SIRO_CLAUDE_ENABLED=1`，另需有可用的 CLI、當輪允許外送且雲端開關為開。
  「請 Claude 協助：解釋排序」直接交單題；語音必須明確點名。符合規則的技術文字
  在本機上下文檢查超限或 60 秒無首段輸出時才轉交，不在已輸出或工具結果之後重送。
  協作只帶當次問題與固定 CLI 指示，不帶 SIRO 組裝的提示、記憶、歷史、音訊、工具或結果。
  字詞過濾不能辨識所有私密內容。若問題可能含敏感資訊，應關閉雲端。
  `SIRO_CLAUDE_BUDGET_CALLS` 預設 5 小時 10 次；`SIRO_CLAUDE_DAILY_BUDGET_CALLS`
  可加每日上限。預留計次，非 token 或金額上限；不涵蓋既有背景任務及 `claude.ask`。
  `SIRO_CLAUDE_TIMEOUT_SECONDS` 預設 50 秒，遇限流遵守回報時間或預設冷卻 15 分鐘。
  可外送的技術回合不借用本機限定的預熱快照，慢機容易達到 60 秒。此輪未重測 35B 速度。
- 回復舊模式：關閉 `SIRO_VOICE_DUPLEX`（`off`）及 `SIRO_PUPS_CLAUDE_ASSIST`（`0`），
  僅在獲准的測試環境重啟殼及 Gateway。關閉協作只停用新路由，不停用原有雲端服務。
  總部仍為 `177d0e3cc01ae44b165e416c02da83105a3bb230`，未合併、標籤、更新部署暫存或上線。

## 可重跑驗證

從此 worktree 執行，Python 使用既有 `.venv`，HOME、pycache、Cargo 與輸出留在隔離目錄。
Rust 首次缺少 Git 忽略的動作資產，VRMA 測試失敗；補唯讀掛載原本的 37 檔後重跑，未改測試。

```sh
repo=/home/jasonliao/文件/Siro/SiroV2
v="$repo/.venv"
r=/var/tmp/siro-astra-pups/runtime
"$v/bin/ruff" check src tests
HOME="$r/test-home" PYTHONDONTWRITEBYTECODE=1 "$v/bin/mypy" src tests/unit/test_{pups_assist,pups_adapter,gsv_tts}.py
suite() {
  env -i HOME="$r/test-home" PATH="$v/bin:/home/jasonliao/.local/bin:/usr/bin:/bin" \
    UV_NO_SYNC=1 UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT="$v" PYTHONPATH="$PWD/src" \
    PYTHONPYCACHEPREFIX="$r/pycache" OPENBLAS_NUM_THREADS=1 LANG=C.UTF-8 "$@"
}
suite pytest -v tests/unit/test_{pups_assist,pups_adapter,model_router}.py \
  tests/integration/test_{gateway_main,native_context_budget,context_budget}.py \
  tests/unit/test_gsv_tts.py tests/test_{barge_in,audio_pipeline}.py \
  tests/contract/test_audio_protocol.py --tb=short -p no:cacheprovider
suite timeout -k 10s 1050s pytest -q --tb=short -o faulthandler_timeout=90
(
  export CARGO_HOME="$r/cargo-home" RUSTUP_HOME=/home/jasonliao/.rustup HOME="$r/test-home" CARGO_NET_OFFLINE=true
  export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER="bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs $PWD/models --ro-bind $repo/models/vrm-renderer/motions $PWD/models/vrm-renderer/motions --"
  cd rust/siro-os && nice -n 15 cargo test --locked -j 1 && nice -n 15 cargo build --release --locked -j 1
)
```

- ruff 通過、變更的 10 檔格式通過、mypy 286 檔通過；相關 pytest 104 通過。
  使用替身模型、合成 CLI 子程序、GSV 替身及 ASGI 斷線；未呼叫付費服務或實際 GPU 合成。
- 全套先跑 4087 通過；補齊兩項取消測試後，於 `6558ac67` 獨立重跑
  **4089 passed、26 skipped、0 failed、12 warnings，366.06 秒**。跳過項為 NATS 2、
  動捕來源 3、Web VRM 14、外部模型與語音 5、Windows 1、既有提示探針 1。
- Rust 20 通過、真人錄音 1 ignored，release 建置成功；既有未使用欄位警告。
  包含回環 HTTP 預覽／附和／指定回合停止、舊事件及播放競爭各 100 次。
- 實際 PipeWire 1.6.2 隔離 daemon（無 session manager 或硬體）載入
  `libpipewire-module-echo-cancel`、`aec/libspa-aec-webrtc`，`pw-dump` 確認虛擬
  source、sink 同一 client、capture 目標為合成 `testmic`，已結束程序。這只驗證節點建立。

下一步：在獲准的 `siro` 測試環境做外放與耳機對照，至少 20 次真人插話，分開記錄
起音到停播、附和誤停、外放自觸發、取消後舊音復活、斷線重連與 GSV 重載時間。
另以合成問題及明確額度測一次真 CLI。未取得結果前，不把字詞分流當作語意理解、
單次預覽當作串流辨識，或把通道並行當成模型已即時回應。
