# 赛后自动复盘

`.github/workflows/auto_analyze.yml` 每 2 小时运行一次 `tools/auto_analyze.py`：

1. 从 OpenDota 拉花名册里每个账号的最近比赛，留下最近 3 天内至少 2 名花名册成员一起打的比赛（小号按 `account_aliases` 并入大号）。
2. 不带口令查线上 `/api/match/<id>?part=summary`：没分析过、报告版本旧、或者还只是录像未解析的基础报告，就需要分析。
3. 带口令调用线上 `/api/match/<id>?analyze=1&part=summary`。线上会自己向 OpenDota 请求解析录像；录像还没解析好时先存基础报告，下一轮再补成录像级报告。

只走线上现有的分析路径（不调用大模型），每轮最多分析 6 场，单场请求 75 秒超时。

## 需要的配置

仓库 Secret `TEAM_TOKEN`，值和网站上填的车队口令相同：

```bash
gh secret set TEAM_TOKEN -R richardlau898-sys/dota-5stack-ledger
```

没配时工作流只检查、在日志里提示有几场待分析，不会报红。

## 手动运行

GitHub → Actions → Auto analyze squad matches → Run workflow，可以改检查天数和本轮上限。

本地只读演练（不带口令，只检查不分析）：

```bash
python3 tools/auto_analyze.py --days 7
```
