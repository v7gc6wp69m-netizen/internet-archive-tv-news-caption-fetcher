# Internet Archive 美国电视新闻字幕语料构建器

用于从 Internet Archive TV News Archive 构建可复现的中美关系电视新闻 segment 语料库。研究期默认固定为 `2026-05-14` 至 `2026-08-14`，正式频道为 `CNNW` 与 `FOXNEWSW`。

本项目只做检索、字幕获取、保守清洗、时间窗口筛选和 segment 构建，不做情感、主题、框架或其他实质性分析。

## 关键接口结论

- `advancedsearch.php` 是目录/metadata 检索层，不适合字幕 Boolean 全文检索。
- 当前 TV 网页使用 `services/search/beta/page_production/?service_backend=tvs` 搜索 closed captions，并返回命中秒数。
- 字幕通过公开的 `{caption_file}?t=start/end` SRT 时间切片获取。
- `MSNBCW` 在研究期内没有连续条目；改名后的 `MSNOW` 是不同 collection，未强行并入。

## 环境与运行

项目包含 `run.ps1`，会优先加载项目内 `.deps`，避免含中文路径下旧 Python 3.14 venv 启动器的问题。

```powershell
python -m pip install --target .deps -r requirements.txt

# 固定单日接口测试
.\run.ps1 .\01_test_archive_access.py

# 三天 CNN pilot 候选与抓取
.\run.ps1 .\02_search_candidates.py --pilot
.\run.ps1 .\03_collect_segments.py --pilot

# 全研究期候选与断点续跑抓取
.\run.ps1 .\02_search_candidates.py
.\run.ps1 .\03_collect_segments.py
```

可用 `IA_PROXY` 指定代理；未设置时脚本检测常见本地代理端口。HTTP 层使用 Session、串行 pacing、短超时、有限重试、指数退避和 `Retry-After`，不会无限 reconnect。

## 筛选与分段

字幕检索分为六组：中美行为者、Trump–Xi、双边关系、经贸谈判、台湾、稳定/冲突。每个 broadcast 最多保留两个相距较远的命中窗口，每个窗口 360 秒。

本地规则要求：

- ±120 秒内至少两次中国锚点证据；
- 同时有显式双边表述、Trump–Xi/美方互动，或更紧密的贸易、台湾、稳定等政策证据；
- 候选窗口间隔不超过 30 秒时合并；
- 最终边界扩展 60 秒。

pilot 人工核验记录位于 `data/test_results/pilot_manual_review.csv`。正式程序使用 `data/collection_checkpoint.json` 断点续跑，成功和已排除 broadcast 都会跳过。

## 输出

- `data/final_segments.csv`：每行一个 segment，含完整文本和绝对时间边界。
- `data/broadcast_manifest.csv`：全部 broad candidates 的字幕与处理状态。
- `data/excluded_broadcasts.csv`：排除原因。
- `data/raw/`、`data/clean/`、`data/metadata/`：参与 segment 构建的可回溯材料。
- `data/collection_report.json`、`DATA_COLLECTION_REPORT.md`：数据收集与 QA 报告。

`data/`、`logs/` 和 `.deps/` 默认不提交到 GitHub，避免公开分发可能受版权保护的字幕。正式阶段新增 broadcast 保存的是最多两个 360 秒命中窗口；pilot 中已有的 broadcast 保留完整节目字幕。分析 within-broadcast 完整性时需注意这一差异。
