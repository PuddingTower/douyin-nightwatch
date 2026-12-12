# DouyinNightWatch

抖音原画视频与图文剧集（含《千禧网络怪谈》等连续推理作品）云端打包与 Gemini Task 全模态解析系统。

## 工作流（零本机媒体上传流量 + 零云端 Cookie）

1. **本机浏览态提取（Ego Lite Profile 6）**：复用本机已登录的抖音浏览器会话，拉取博主完整作品清单、最高画质 H.264/1440P 无水印 CDN 签名直链、图集原图及置顶/高赞评论，打包为约 50 KB 的清单 JSON（不含任何 Cookie 或账号凭证）。
2. **GitHub Actions 云端并行打包（`pack.yml`）**：8 个并发 Runner 直接从 ByteDance CDN 拉取原画流与图集原图，**不降帧、不有损重压视频**（`-c copy -movflags +faststart`），并额外抽取最高分辨率（如 `1920x1440`）场景变化关键帧，上传至 `media-inbox` Release 并生成按时间/集序排列的 `data/queue.json`。
3. **Gemini Task 全模态精读（Profile 8）**：先并发完成逐集硬转录（聊天窗口/表格/乱码原文/闪帧/热评），再严格按集序串联全案时间线与人物状态推演，写入私有 Google Docs。
4. **Apps Script 自动回传（`DouyinNightWatchOrchestrator.gs`）**：每 5 分钟自动收割 `DouyinNightWatch_Report_*` 并触发 `harvest.yml` 发布至 GitHub Pages 阅览室：https://puddingtower.github.io/douyin-nightwatch/
