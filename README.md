# Internet Archive TV News 字幕可行性测试

这是一个面向计算社会科学研究的现代 Python 最小实现，用于验证以下链路：

> 关键词检索 → broadcast identifier → metadata → 字幕文件识别 → 时间切片获取 → 纯文本清洗

当前测试范围被有意固定为 `CNNW + 2026-05-15 + China`。项目不会下载视频，也不会自动
启动 2026-05-14 至 2026-08-14 的大规模采集。

实测于 2026-08-14：Advanced Search 返回 24 条候选节目；选中的 `CNN This Morning`
成功取得 2,007 条字幕 cue，清洗后约 10,204 词，其中完整词 `China` 出现 53 次。
这些数字是接口当时状态的可复现记录，不保证未来检索排序完全相同。

## 环境

- Python 3.14+
- 现代依赖：`requests`、`pandas`
- 不使用：`iatv`、`pycaption`、`future`

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

如果本机使用代理，可设置 `IA_PROXY`，例如：

```powershell
$env:IA_PROXY = 'http://127.0.0.1:7897'
```

代理不是必需条件。未设置时，测试脚本会检查常见的本地代理端口；找不到则直接连接。HTTP 请求使用同一个
连接池，设置连接/读取超时、有限次数重试、指数退避、`Retry-After` 支持和请求间隔，
不会无限 `reconnect`。

## 运行第一阶段测试

```powershell
python .\01_test_archive_access.py
```

脚本将：

1. 用 Advanced Search API 搜索当天 CNNW 中包含 `China` 的 broadcast；
2. 用 `https://archive.org/metadata/{identifier}` 获取 metadata 和文件列表；
3. 从 metadata 实际识别字幕文件，不假定文件名；
4. 对受限 TV News 字幕使用公开时间切片 `?t=start/end`，按 60 秒窗口串行获取 SRT；
5. 保存统一节目内时间戳的原始 SRT、清洗文本、完整 metadata 和机器可读测试报告。

输出目录：

```text
data/raw/
data/clean/
data/metadata/
data/test_results/
logs/
```

字幕清洗会移除序号、时间戳和标签，合并完全重复、前缀扩展和保守的词尾/词首滚动重叠。
原始 SRT 始终保留，便于复核。

生成的 `data/` 与 `logs/` 已被 `.gitignore` 排除，不会随代码仓库发布。

## 当前接口结构

- 检索：`https://archive.org/advancedsearch.php?...&output=json`
- metadata / 文件清单：`https://archive.org/metadata/{identifier}`
- item 页面：`https://archive.org/details/{identifier}`
- 字幕切片：`https://archive.org/download/{identifier}/{caption_file}?t={start}/{end}`

TV News 字幕文件在 metadata 中可能标记为 `private: true`。此时整文件 URL 可能返回空内容，
但时间切片是公开的正常访问方式。脚本只获取字幕和 metadata，不尝试绕过访问控制。

## 研究伦理与版权

- 只访问 Internet Archive 正常公开提供的搜索、metadata 和字幕时间切片接口。
- 不绕过登录、付费墙、访问控制或速率限制。
- 字幕可能受原广播机构版权保护。本仓库只发布抓取与清洗代码，不分发抓取到的字幕语料。
- 使用者应根据所在地法律、Internet Archive 使用条款及研究机构规范自行判断合理使用范围。
- 建议在论文或数据说明中记录检索日期、完整查询、identifier、接口 URL 和清洗版本。

## 已知限制

- TV closed captions 本身可能包含拼写错误、错断句、广告和滚动重复。
- Advanced Search 的命中数和排序会随 Archive 索引更新而改变。
- 一个小时节目通常需要约 61 次字幕窗口请求，因此正式扩展时必须保留限速、缓存和断点续跑。

## 后续阶段

只有第一阶段通过后才创建 `02_search_candidates.py` 与 `03_download_transcripts.py`。
在获得确认前，不启动三个月大规模任务。
