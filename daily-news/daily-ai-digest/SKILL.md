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

运行开始前先完整重读本文件，确认评分规则与约束后再执行以下步骤。

1. 读取 `daily-news/config.json`。用户指定日期时以用户为准，否则用今天（Asia/Shanghai）。
2. 针对 `topics` 逐条执行 WebSearch：每条主题至少生成 2 组中英文查询，并补充站点限定检索（官方博客/发布页、arXiv、LMArena、Artificial Analysis、SuperCLUE 等榜单页）；同时检索社区热度（Hacker News 首页、GitHub Trending、微博热搜、V2EX 热帖）做交叉验证。只接受 `recency_hours` 时间窗内、带来源链接的消息。
3. 事件聚类：同一事件的多篇报道合并为一条候选，统计独立来源数，转载和通稿不重复计数。
4. 先按下方「关注度评分」逐条打分并写入侧车文件 `daily-news/digest/YYYY-MM-DD.scores.json`（结构见「评分记录」），再按分数取前 `max_items` 条；同分时一手来源优先。
5. 按 `sections` 结构写 Markdown：
   - 首行 `# AI 行业日报 · YYYY-MM-DD`
   - 每个 section 下用有序列表，每条一句事实 + `[来源](URL)`
   - 最后一节写 1 段 2~3 句的当日观察，只做归纳，不引入新事实
6. 写入 `daily-news/digest/YYYY-MM-DD.md`，同日文件已存在时覆盖。
7. 推送：

```powershell
pwsh -File daily-news/daily-ai-digest/scripts/push_feishu.ps1 -MarkdownPath daily-news/digest/YYYY-MM-DD.md
```

   Windows PowerShell 5 环境用 `powershell -File` 替代 `pwsh -File`。先加 `-DryRun` 可校验卡片内容而不发送。

## 关注度评分

对每条聚类后的候选按下列信号累加，得到关注度分数：

| 信号 | 判据 | 分值 |
|---|---|---|
| 一手发布 | 官方博客、发布页、论文原页、榜单官方页 | 3 |
| 多源独立报道 | 同一事件 ≥3 家独立媒体 +2，恰好 2 家 +1 | 0~2 |
| 榜单/评测变化 | LMArena、Artificial Analysis、SuperCLUE 等榜单名次或分数变动 | 2 |
| 社区热榜 | 进入 HN 首页、GitHub Trending、微博热搜、V2EX 热帖 | +1 |
| 头部公司动态 | OpenAI、Google、Anthropic、Meta、字节、阿里、DeepSeek 等 | +1 |
| 传闻或单一非官方来源 | 无官方确认、仅一家自媒体 | 0，且必须标注「传闻」 |

补充规则：

- 同一事件只取分数最高的来源作为正文链接，其余来源只计入"独立来源数"。
- 营销稿、纯通稿转述、没有具体事实（无版本号/参数/时间/数据）的条目直接剔除。
- 评分和入选理由只用于内部排序，不写进日报正文。

## 评分记录

每次运行必须在 `daily-news/digest/YYYY-MM-DD.scores.json` 写出评分明细，供事后抽查；该文件不推送、不并入日报正文。

```json
{
  "date": "YYYY-MM-DD",
  "generated_at": "ISO8601",
  "candidates": [
    {
      "title": "事件标题",
      "primary_source": "https://...",
      "flags": {
        "official_first_party": true,
        "independent_source_count": 3,
        "ranking_change": false,
        "community_hotlist": false,
        "top_company": true,
        "rumor_single_source": false
      },
      "score": 6,
      "selected": true,
      "reason": "官方一手 + 3 家独立报道 + 头部公司"
    }
  ]
}
```

`score` 按「关注度评分」累加计算；`selected` 表示是否进入日报；`reason` 用一句话说明得分构成。

## 约束

- 不编造标题、数字、日期和链接；检索不到就如实少写，并在日报末尾说明缺口。
- 宁缺毋滥：候选不足 `max_items` 时少写，并在末尾注明"今日重大动态有限"，禁止凑数。
- 同一事件多个来源只保留最权威的一条。
- 推送失败不重试超过 1 次，保留日报文件并把错误原文报告给用户。
- 评分记录文件必须生成，即使跳过推送也要写；文件不推送、不并入日报正文。
- 不要把完整日报正文重复输出到聊天里，最多给 3 条要点摘要。

## 定时任务

本 skill 不创建定时任务。用户需要每天自动生成时，用 Schedule 工具创建 cron 任务（建议 `30 8 * * *`，Asia/Shanghai），任务内容写明：每次运行前重新完整读取 `daily-news/daily-ai-digest/SKILL.md`，读取 `daily-news/config.json`，按评分表逐条打分并先把评分明细写入 `daily-news/digest/YYYY-MM-DD.scores.json`，再按分数生成当天日报并调用 `daily-news/daily-ai-digest/scripts/push_feishu.ps1` 推送。
