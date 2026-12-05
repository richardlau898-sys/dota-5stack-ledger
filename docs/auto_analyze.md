# 赛后自动复盘

`.github/workflows/auto_analyze.yml` 每 2 小时运行一次 `tools/auto_analyze.py`：

1. 花名册用网站自己的 `iter_roster_accounts` 读（`account_aliases`、`merged_into`、`account_ids`、`merge_accounts_enabled` 的处理和网站一致）。每个账号从 OpenDota 拉一次最近比赛，留下最近 3 天内**同一边**至少 2 名花名册成员的比赛：一个人的大号小号只算一次，对面的花名册成员不算一起打，没有 `player_slot` 的不知道在哪边、不计入。
   OpenDota 请求之间停 1 秒；遇到 429/5xx 最多请求 3 次，按 `Retry-After` 等待（没有就 2、4 秒），单次等待超过 60 秒或整轮累计超过 120 秒就放弃这个账号，并写进汇总的 `opendota_failed`。
2. 不带口令查线上 `/api/match/<id>?part=summary`，按这个顺序排队：没分析过 → 报告版本旧 → 录像未解析的基础报告（只重试开赛 24 小时内的比赛，更早的不再自动重试）。已是最新录像级报告的跳过。同一类里新的在前。
3. 带口令调用线上 `/api/match/<id>?analyze=1&part=summary`。线上会自己向 OpenDota 请求解析录像；录像还没解析好时先存基础报告，下一轮再补成录像级报告。
   - 线上返回 401/403：口令不对，立刻停止，剩下的顺延。
   - 带口令的请求不跟随重定向（防止口令被转发到别的地址）；遇到重定向会停止，并提示把仓库变量 `PUBLIC_APP_URL` 改成最终地址。
   - 线上返回 `stale`（重算失败，给的是旧报告）：记为失败，不算已分析。

只走线上现有的分析路径（不调用大模型），每轮最多分析 6 场，单场请求 75 秒超时。网络错误（超时、连不上、连接被重置）只记在那一场或那个账号上，后面的照常处理。整轮最多用 15 分钟（工作流超时 20 分钟），用完时剩下的比赛顺延到下一轮。

## 退出码

先处理完所有比赛、打印汇总 JSON，再决定退出码。有任何失败就返回 1（工作流报红）：

- `stopped`：口令被拒或带口令的请求被重定向
- `failed`：查线上状态或分析失败（含网络错误、线上返回 stale）
- `opendota_failed`：OpenDota 账号拉不到
- `fatal`：脚本自身出错（例如花名册读不了）

只是顺延（没配口令、达到每轮上限、时间用完）或跳过的，返回 0。

## 需要的配置

仓库 Secret `TEAM_TOKEN`，值和网站上填的车队口令相同：

```bash
gh secret set TEAM_TOKEN -R richardlau898-sys/dota-5stack-ledger
```

没配时工作流只检查、在日志里提示有几场待分析；检查本身没出错就不报红。

站点地址取仓库变量 `PUBLIC_APP_URL`（没配时用 `https://dota-ai-analyst.vercel.app`）。

## 手动运行

GitHub → Actions → Auto analyze squad matches → Run workflow，可以改检查天数和本轮上限。

本地只读演练（不带口令，只检查不分析）：

```bash
python3 tools/auto_analyze.py --days 7
```
