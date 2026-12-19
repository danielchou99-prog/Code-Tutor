# Code Tutor 計畫文件

這個資料夾集中保存 Code Tutor 各項功能的計畫與進度，讓開發前先確認目的、執行順序和完成標準。

## 使用規則

1. 開始製作或修改網站內容前，先建立或更新對應的計畫書。
2. 計畫書必須同時提供技術計畫和容易理解的簡易說明。
3. 開發過程要更新完成狀態；完成後要記錄驗收結果。
4. 需要使用者安裝軟體、登入服務或操作管理介面時，要另外列在「需要手動操作」段落。
5. 新的大型功能建立獨立文件；小型修正更新最相關的既有文件。

## 文件格式

每份計畫書原則上包含：

- 文件狀態與最後更新日期
- 目標與範圍
- 目前進度
- 詳細計畫
- 簡易說明
- 驗收標準
- 需要手動操作的事項
- 風險與後續方向

## 現有計畫

- [Online Compiler 建立計畫](online-compiler.md)：C++ 線上編譯器、Docker 隔離環境、安全限制與上線準備。
- [公開測試版保護計畫](public-beta-protection.md)：Rate limit、最大並行數、工作佇列、Frontend 狀態與安全 LAN 存取。
- [檔案導覽與題目標籤計畫](workspace-navigation-and-problems.md)：置中導覽、檔案首頁、專案入口、題目搜尋與標籤篩選。
- [多標籤搜尋與 Interactive Console 計畫](problem-search-and-interactive-console.md)：`#` 多標籤解析、專案卡片簡化、Batch Input 與即時互動 Console。
- [免費 AI 與帳號管理計畫](ai-account-foundation.md)：Supabase Auth、使用者自備 Groq key、AI Tutor API 與安全保存方式。
- [帳號系統實作計畫](account-system.md)：Supabase Cookie-based Auth、註冊登入、確認信、密碼更新與後端 JWT 驗證。
- [檔案管理與自訂標籤計畫](file-management-and-tags.md)：使用者專屬資料夾與專案、`#` 多標籤、階層導覽及專案程式碼保存。
- [Groq AI 安全連線實作計畫](groq-ai-connection.md)：AI 連線資料表、API Key 加密保存、受保護的後端 API 與帳號設定介面。
- [訪客檔案工作區計畫](guest-file-workspace.md)：未登入也能使用檔案編輯器，按 Save 時才要求登入，登入後自動匯入成專案。
- [APCS 訓練第一階段計畫](apcs-training-phase1.md)：APCS 級別與考點標籤、範例一鍵載入與比對、提交結果與提交歷史（尚未實作，班級功能延後），以及題目頁作答注意事項。使用者條款已於 2026-12-13 決定移除。
- [新專案預設 Hello world! 計畫](default-hello-world.md)：新建專案與訪客工作區的預設程式統一為輸出 Hello world!。
- [AI 導師升級計畫](ai-tutor-upgrade.md)：程式碼複製、引導／講解／解答模式、平台免費額度與更換供應商（第一階段實作中）。
- [AI 平台免費額度計畫](ai-platform-quota.md)：使用者免金鑰的每日免費次數、Groq 與 Cloudflare 備援、額度資料庫（已上線，Groq 單一供應商）。
- [批量出題計畫](problem-batch-authoring.md)：分批撰寫原創題目、沙箱自動檢查、匯入為草稿，不需操作 Supabase（工具與 3 題草稿已完成，等待審題）。
