---
name: daily-ai-digest
description: 生成当日 AI 行业日报并推送到飞书。当用户要求生成今日 AI 日报、每日资讯汇总、行业动态简报，或把日报推送到飞书时使用。不用于单条新闻问答、非 AI 行业选题或历史日报改写。
---

# Daily AI Digest

生成当天（或指定日期）的 AI 行业日报：检索 → 筛选 → 按固定结构写 Markdown → 推送飞书。

## 配置

读取本目录上一级的 `config.json`（即 `daily-news/config.json`），字段含义：

- `topics`：检索主题，每条是一个检索方向
- `sections`：日报的章节标题，按顺序输出
- `max_items`：全部条目总数上限
- `recency_hours`：只收录最近多少小时内的消息
- `webhook_url`：飞书机器人地址（仅本地使用，不对外分发）

Webhook 解析顺序：命令参数 `-Webhook` > 环境变量 `DAILY_NEWS_WEBHOOK` > `config.json` 的 `webhook_url`。三者都没有时跳过推送，只落盘日报并明确告知用户。

## 流程

1. 读取 `daily-news/config.json`。用户指定日期时以用户为准，否则用今天（Asia/Shanghai）。
2. 针对 `topics` 逐条执行 WebSearch，中英文关键词都要尝试；只保留 `recency_hours` 时间窗内、有明确来源链接的消息。
3. 去重并按重要性排序（模型/产品发布 > 榜单与评测变化 > 公司动态），总条数不超过 `max_items`。
4. 按 `sections` 结构写 Markdown：
   - 首行 `# AI 行业日报 · YYYY-MM-DD`
   - 每个 section 下用有序列表，每条一句事实 + `[来源](URL)`
   - 最后一节写 1 段 2~3 句的当日观察，只做归纳，不引入新事实
5. 写入 `daily-news/digest/YYYY-MM-DD.md`，同日文件已存在时覆盖。
6. 推送：

```powershell
pwsh -File daily-news/daily-ai-digest/scripts/push_feishu.ps1 -MarkdownPath daily-news/digest/YYYY-MM-DD.md
```

   Windows PowerShell 5 环境用 `powershell -File` 替代 `pwsh -File`。先加 `-DryRun` 可校验卡片内容而不发送。

## 约束

- 不编造标题、数字、日期和链接；检索不到就如实少写，并在日报末尾说明缺口。
- 同一事件多个来源只保留最权威的一条。
- 推送失败不重试超过 1 次，保留日报文件并把错误原文报告给用户。
- 不要把完整日报正文重复输出到聊天里，最多给 3 条要点摘要。

## 定时任务

本 skill 不创建定时任务。用户需要每天自动生成时，用 Schedule 工具创建 cron 任务（建议 `30 8 * * *`，Asia/Shanghai），任务内容写明：读取 `daily-news/config.json`，按 daily-ai-digest skill 生成当天日报并调用推送脚本。
