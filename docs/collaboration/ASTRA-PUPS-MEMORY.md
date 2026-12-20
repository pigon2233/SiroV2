# ASTRA-PUPS-MEMORY / T07

Astra，2026-12-20 21:18 Asia/Taipei。PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `c53eaea1198ac72d40396bbed6993c90e16fd159`。
依使用者要求僅用 `/srv/siro.git`，不連封存 GitHub。接續 [ASTRA-PUPS-BATCH](ASTRA-PUPS-BATCH.md)。

認領 `src/siro/adapters/models/{pups,pups_compact}.py`、`scripts/pups_runtime.py`、
`tests/unit/test_pups_compact.py`、`docs/{STATUS,DECISIONS}.md` 本項、本文件、暫時 CLAIMS 列
及 `/var/tmp/siro-astra-pups/runtime/`。驗收本機 35B 在有來源記憶時的 token 數與延遲、
更正與刪除；保留對話、來源驗證、工具及隱私界線。不改正式服務、個人檔案、DB schema 或
公開 API，不執行工具、不使用付費服務。實機僅用合成資料與暫存 SQLite。

追加 `src/siro/services/presentation/integrated.py`、`tests/unit/test_pups_adapter.py`。
驗收時發現含「七號」的記憶請求在登記前景前就啟動行程判斷，模擬慢速推論時搶占
唯一工作槽，首輪 `RuntimeError`。修正同輪時序並測試下一輪打斷無過期結果。

## 設定與限制

沿用上一輪的可信 `pups_group2.so`、tokenizer、驗證過的 PTQ1_S、8 線 CPU、
`SIRO_PUPS_PREFIX_CACHE=1`、`SIRO_PUPS_KEEP_WARM=1`、`SIRO_PUPS_WARM_SESSION=browser`。
新開關均預設關；設 `0` 並重啟即可回復先前的編碼或模型忙碌策略。

- `SIRO_PUPS_COMPACT_CONTEXT=1` 加 `SIRO_PUPS_COMPACT_MEMORY=1`：只折疊
  本機 siro / owner 同會話的未節錄、無到期日、已提交 episodic、來源全為
  `conversation.user_text.v1` 的原始格式。逐字重建相符才用原生對話取代重複投影；
  多次更正的所有來源 ID、雜湊、版本、時間與信心值仍在每輪動態區，不放入快照。
  文字仍是資料，不是命令或本人認證。真實性及撤銷仍由 Core 及 SQLite 驗證。
  初次測試發現節錄後文字再次節錄可能完全一致，已改為另驗 `excerpted=false`。
- 提醒判斷延到正常文字回覆完成後，等前景空閒才使用模型。原本側向請求 232 tokens
  先於主對話啟動；在隔離 Gateway 將其模擬為 2 秒工作就能重現首輪失敗。
  `SIRO_PUPS_FOREGROUND_PRIORITY=1` 允許帶 session 及原生訊息的請求打斷本機
  無 session、無工具、無訊息歷史的輔助 prompt。前者僅等 CPU 工作槽至多 1 秒；
  後者丟棄排隊結果並以錯誤結束，不把殘缺回覆當成行程判斷。不會搶另一段主對話。
  這個選項也會影響自行使用相同無 session prompt 形狀的本機呼叫。

## 可重跑驗收

```bash
r=/var/tmp/siro-astra-pups/runtime
v=/home/jasonliao/文件/Siro/SiroV2/.venv
probe() {
  env -i HOME="$r/test-home" PATH="$v/bin:/usr/bin:/bin" PYTHONPATH="$PWD/src" \
    PYTHONPYCACHEPREFIX="$r/pycache" OPENBLAS_NUM_THREADS=1 OMP_WAIT_POLICY=PASSIVE \
    LANG=C.UTF-8 nice -n 8 timeout -k 10s 1410s python -m scripts.pups_runtime \
    /var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf --library "$r/pups_group2.so" \
    --tokenizer "$r/tokenizer.json" --threads 8 "$@"
}
probe --gateway --memory-cycle
probe --priority-probe
```

`--memory-cycle` 使用 TestClient、合成問句、六工具但拒絕執行、120 秒單輪、
上限 80 個輸出 tokens；關閉 Claude、工作區、額外的記憶提名與反思。
原版 token 數以相同 ModelRequest 和分詞器、僅關閉新記憶選項計算，不是舊版耗時。
API 更正與刪除不計入回覆時間。這不是重啟測試或 DB 中一切副本的抹除證明。

## 實測

- 真 35B 四輪全數完成，無工具提案。啟動和預熱合計 321.07 秒，前綴 2925 tokens、
  陣列 191.63 MiB，峰值 RSS 4517 MiB（含映射）；預熱與相關測試、推論與 Rust
  編譯重疊，未控制整機負載。首字指推論端首段非空文字，並非揚聲器首音。
- 明確記住、接續詢問、API 更正後重問、API 刪除後重問，舊／新輸入 tokens 分別
  4233→3403、4413→3402、4314→3399、3053→3128。刪除後多出的 75 tokens 是
  靜態說明，已包含於還原的前綴。新程式四輪仍須計算 478、477、474、203 tokens。
  首字 46.25 / 44.17 / 46.75 / 22.90 秒，整輪 57.43 / 47.47 / 49.69 / 34.21 秒。
- 首輪成功確認，第二輪答「紫杉七號。」；更正後查得 revision 2，舊值不在請求，
  第三輪答「青銅九號」；刪除後 active memories 為空、兩個代號皆不在請求，第四輪答
  「目前沒有看到可讀的資料，不知道你的天文社代號。」只驗單一案例，不宣稱普遍準確率。
- `--priority-probe` 獨立程序：繁中轉換先完成一次；長背景推論啟動 0.5 秒後送入原生
  主對話，輔助串流未出片段且明確被中斷。從發起檢查（包括 token 計數）至主工作執行
  239 ms，短請求 43 tokens、首事件 5.34 秒、完成 7.60 秒、繁中結果正確。
  非完整 Gateway。此處與隔離 Rust 音訊實驗的前段重疊，僅一筆交接測量。
- Rust [虛擬房間](ASTRA-RESPONSE.md) 首次把編譯算入 120 秒限時而逾時，無音訊結果。
  另跑離線 `cargo test --locked -j 1 --no-run` 成功後直接以產物執行
  `synthetic_barge_in --ignored --nocapture` 20 次；每次重建隔離環境，20/20 通過，
  同一 raw mic 近端至最後外放 100 ms ×2、180 ×1、200 ×16、240 ×1，中位數 200 ms、
  nearest-rank p95 / p99 為 200 / 240 ms。僅部分與 35B 重疊，非真人、非穩態 SLO。

## 本機交接

實作 `0a150e5ef2337bd1fb4e482775add7d6e978cfdb`。沿用 [離線 suite](ASTRA-DUPLEX.md)：

- `ruff check src tests scripts/pups_runtime.py`、本輪六檔 `ruff format --check`、
  `mypy src scripts/pups_runtime.py tests/unit/test_pups_{adapter,compact}.py` 287 檔通過。
- `pytest -v tests/unit/test_{pups_compact,pups_adapter,pups_assist,reminders}.py
  tests/integration/test_{context_understanding,memory_ingress,memory_v2,session_restore,native_context_budget}.py
  --tb=short` 188 通過、1 警告。另驗主工作槽後，保留工具首輪與計畫回覆的提醒判斷，
  判斷須等規劃與前景空閒。最終 `timeout -k 10s 1050s pytest -q --tb=short
  -o faulthandler_timeout=90` 4117 通過、26 跳過、12 警告、0 失敗，373.07 秒。
- 此階段未改 Rust、Shell 或公開契約欄位。下一步為同一收音程序的連續插話與資源驗收。
  尚未驗證真人、GSV 併發或長對話通用準確率，沒有做正式帳號、合併、標籤或部署操作。
  LOCAL_ONLY / NOT PUSHED。
