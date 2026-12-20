# ASTRA-AUDIO-SOAK / T16

Astra，2026-12-20 21:40 Asia/Taipei，PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `5c1b4ebf8a8e08aa9bbd19cb2949e2c9bc3c4e69`。
僅核對 `/srv/siro.git`，依使用者指示不操作封存 GitHub。接續 [T07](ASTRA-PUPS-MEMORY.md)。

範圍：`rust/siro-os/src/audio.rs`、`rust/siro-os/src/audio/{duplex,virtual_room}.rs`，
`docs/{STATUS,DECISIONS}.md` 本項、本文件、暫時 CLAIMS 列、隔離 runtime。
同一收音工作階段與虛擬 PipeWire 房間，預熱五分鐘後連續 100 次插話，檢查回音誤停、
近端保留、殘留播放、檔案描述符及程序記憶體。只用合成訊號，禁止實機麥克風、
桌面音效、正式服務與帳號變更。結果不可等同真人插話或生產環境長時測試。

## 重現與修正

- 接續前輪各自重開的 20 次[虛擬回灌](ASTRA-RESPONSE.md)。改為不重啟收音、
  WebRTC 與私有音訊伺服器。每輪單獨建立播放及觀測程序，先收 2 秒純外放，
  確認循環回灌存在且未起音，再混入 650 ms 的近端訊號。檢查暫停、口型、
  原始 mic 尾端靜音、完成的 WAV 有至少 160 ms 近端、放掉 clip 後無播放器或暫存檔。
- 未改產品時，第 12 次暖機發生純播放誤停（48.19 秒）；加診斷後第 3 次重現。
  30 ms 回音幀雖然填零，帶通濾波器仍會有殘值，累計 156 ms 就誤判為近端。
  改用明確的回音狀態打斷未完成起音，保留 300 ms 預錄時間軸。單用此修正
  第 13 次仍誤停；同延遲分三段估算消音增益後第 6 次仍發生。
- 合成訊號頻譜診斷第 4 次重現：播放基頻被消去，約 500 Hz 的諧波仍突出，
  五幀連續被計入。已移除診斷列印。增加[窄頻殘響判定](../DECISIONS.md)，
  只比對目前播放器的近期波形，不以測試音高為規則。獨立測試另用三種基頻、
  變動增益、弱參考、過期參考、混音及安靜短句。未改其他模式的起音與結束門檻。
- 第一版只檢查單一分量。release 100/100，中位數 210、p95/p99 240/240 ms；
  debug 第 94、98、99 次分別 520、460、500 ms，第 100 次 720 ms，未保留
  160 ms 近端，失敗。診斷版另跑 100/100，未穩定重現；另一次改變近端音量
  包絡的實驗第 4 次在近端開始前誤停。
  改用 2200/4200 近端振幅，獨立重現累計 120 ms 被強回音清除，首輪 440 ms，
  並非已證實第 100 次的唯一成因。最終版支援同一窗的兩個分量，且候選起音中
  檢查是否存在播放中沒有的顯著分量，保留混音交給正常 VAD。未降低任何測試要求。
- 待機分位數改用固定空間選取，預錄緩衝改成固定容量的 byte ring，避免每 30 ms
  配置、回收兩個 Vec。和原本排序結果、環形緩衝跨界後的完整起音 PCM 逐項比對。

## 重跑

從隔離工作樹的 `rust/siro-os` 執行。只有一般測試需掛入未追蹤的 VRMA 資產；
虛擬房間自行以 `bwrap` 隔離 `/dev`、`/tmp`、網路、PID、DBus 與 HOME，
不能再加外層 runner。RTKit、系統 DBus、FUSE 在隔離環境不可用。

```bash
r=/var/tmp/siro-astra-pups/runtime
export HOME="$r/test-home" CARGO_HOME="$r/cargo-home" RUSTUP_HOME=/home/jasonliao/.rustup
export CARGO_NET_OFFLINE=true LANG=C.UTF-8 PATH=/home/jasonliao/.cargo/bin:/usr/bin:/bin
rustfmt --edition 2024 --check src/audio.rs
export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER='bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /var/tmp/siro-astra-opt/models --ro-bind /home/jasonliao/文件/Siro/SiroV2/models/vrm-renderer/motions /var/tmp/siro-astra-opt/models/vrm-renderer/motions --'
nice -n 15 cargo test --locked -j 1
nice -n 15 cargo build --release --locked -j 1
unset CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER
cargo test --locked -j 1 synthetic_barge_in -- --ignored --nocapture
nice -n 15 cargo test --release --locked -j 1 synthetic_idle_vad_cost -- --ignored --nocapture
cargo test --locked -j 1 synthetic_mixed_levels -- --ignored --nocapture
cargo test --release --locked -j 1 synthetic_mixed_levels -- --ignored --nocapture
cargo test --locked -j 1 synthetic_duplex_soak -- --ignored --nocapture
cargo test --release --locked -j 1 synthetic_duplex_soak -- --ignored --nocapture
```

暖機至少 300 秒，之後另計 100 次。中位數取第 50、51 筆平均，p95/p99 取排序後
第 95、99 筆。以同一個未消音的虛擬 mic 首個近端到最後外放基頻區塊計算，
解析度 20 ms，並非第一個語音 token、真實房間停播或完整取消的時間。
每輪結束比較 Rust 測試程序的 FD、執行緒數並取樣 VmRSS；不含其他程序，
不是瞬間峰值或整機資源。兩種建置各自使用獨立的私有房間，時間部分重疊。

## 最終驗證

- `rustfmt`、release 建置成功；一般 `cargo test` 26 通過、5 忽略，0 失敗。
  既有 `api.timestamp`、`vrma.name` 未讀警告。單次隔離插話另測 200 ms。
  弱近端與振幅交錯的混合案例各 5 次，debug 10/10、release 10/10，最慢分別
  320、460 ms；不能從標準混音推論所有音量都達標。未讀取真人錄音。
- release 待機微基準，先暖機一次，七組各 20,000 幀，每幀 30 ms 合成安靜 PCM。
  原實作各組每幀均值的中位數 4431 ns，修改後最終樣本 3119 ns，少約 30%。
  中途兩次為 3611、2879 ns。背景負載未固定，僅代表此函式，非整機 CPU 節省，
  也不代表播放中的殘響分析成本。
- 相同最終產品碼的標準混音長測（啟動後另加混音測試及雙分量單元測試，標準
  場景參數不變）：debug 暖機 74 次 / 300.14 s，計分 100/100，中位數、p95、p99
  均 220 ms，RSS 起始／最高取樣／結束 12400 / 12580 / 12580 KiB。
  release 暖機 75 次 / 302.05 s，計分 100/100，中位數 220、p95 220、p99 240 ms，
  最慢 400 ms，RSS 三者均 6756 KiB。計分各輪均 5 FD（含列舉本身）、3 執行緒，
  未觀察到純播放誤停或近端保留不足；不推論長期無洩漏或真實誤判率為零。

## 本機交接

實作 `8c45cd53596030e097eddbf0301edf340714b2a5`，LOCAL_ONLY / NOT PUSHED。
提交後有 `git-lfs` 不在 PATH 的 hook 警告，僅提交 Rust 與 Markdown，未改 LFS 或設定。
本段未變動 Python、Rust 陪伴核心、Shell、契約、部署、正式帳號或任何預設開關。
`SIRO_VOICE_DUPLEX=off` 回到原預設半雙工；若需連待機改動一併撤回，於獨立分支
反向套用該實作並重跑測試。尚未合併、打標籤或部署。

下一階段需另驗真人開口與外放、真實 GSV 和 35B 同時運作、近似同音高的弱聲、
不同環境及更長時間的插話。分開量測 A08/A09、真值到起音事件、取消到最後輸出；
本次虛擬合成單一間隔不能取代這些驗收。T16 仍為 PARTIAL。
