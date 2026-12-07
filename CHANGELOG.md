# Changelog

本文件记录 xianyu-search 的重要变更。版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.3.0+hardened] - 2026-12-07

基于 0.2.0（f56cb74）的第二轮星鉴审计返工（P1-a/b/c/d + P2 吸收项）。

星鉴三审（safe_to_deploy）后吸收两条 Low 建议：转义 token 集补 `*`（强调类带内伪造中和，幂等保持）；version 白名单正则收紧拒绝纯点号段。

### 安全加固
- **Markdown 转义收口（P1-a）**：报告的关键词标题、批次备注、地区过滤、地区分布 bullet 全部过 `escape_md`；`escape_md` 重写为分词转义，**幂等**（重复调用不翻倍反斜杠，测试钉住）；新增负向测试断言渲染全文无活 HTML 标签/活链接。
- **chmod 爆炸半径（P1-b）**：`ensure_private_dir` 只对**本次新建**的目录设 0700（逐层创建、逐层补 chmod，修复中间层继承 umask 0755 的漏洞）；已存在目录权限过宽只告警不修改；粘滞位目录（/tmp 类）绝不动。
- **数据目录围栏代码强制（P1-b，红线 4）**：新增 `ensure_within_data_dir`（realpath 严格位于 `data_dir()` 内，越界抛 `XianyuError`，stdout JSON + 退出码 2）。入口：`login --state`、`search --state/--out`、`analyze --out`、`export --csv/--json/--out`（含 `--trend --csv`）、`watch --state`。
- **写盘出口全保护（P1-c）**：`export --trend --csv` 从裸 `open()` 改走 `write_trend_csv`（0600 + CSV 公式中和 + BOM）；`store.connect()` 对同目录 `xianyu.db-wal/-shm` 一并收紧；analyze 报告与 export CSV/JSON 统一走 `write_bytes_private`（`os.open(0o600)` 建文件），消除 write-then-chmod 窗口。
- **代理劫持闭合（P2，红线 1 代码侧）**：`MtopClient` 的 httpx 客户端 `trust_env=False`，不再被 `HTTP(S)_PROXY`/`SSL_CERT_FILE` 环境变量劫持出流。
- **URL 路径注入防护（P2）**：`MtopClient.request` 的 `version` 参数限 `^[0-9]+(\.[0-9]+)*$`（纯点号路径段拒绝）。
- **3xx Location 回显消毒（P2）**：只记状态码 + 过滤控制字符 + 截断 120 字符的 Location。
- **符号链接预置防护（P2）**：`dump_json_atomic` 临时文件改 `O_CREAT|O_EXCL` 创建，冲突加随机后缀重试 3 次。
- **依赖全量锁定（P2）**：`requirements.lock` 由 2 直接包扩为 httpx+playwright 全传递闭包（11 pin，源自审计环境 pip freeze）；CI 安装改 `pip install -r requirements.lock`（红线 2 一致性）。

### 文档-代码对质
- SKILL.md 红线 4 与所有示例路径改为数据目录内（`--out report.md` → `~/.xianyu-data/results/report.md` 等）；`export` 无参默认从 CWD 改为 `results/`。
- doctor 依赖缺失提示改运维归因（不再诱导 `pip install`）；api_reference doctor 节如实描述数据目录副作用。
- evals id=2 删除「系统计划任务」奖励断言，与 SKILL.md「调度层由 Hermes cron 配置」对齐。

## [0.2.0] - 2026-08-20

### 新增
- `watch` 命令：周期性抓取并只报告新增商品（间隔最低 30 分钟）。
- `trend` / `history` / `batches` 命令：多批次行情趋势、单商品价格历史、批次管理。
- `export` 命令：CSV（utf-8-sig，Excel 友好）/ JSON 明细与趋势导出。
- 分析报告新增：标题属性命中、挂牌最多卖家、与上一批次对比。
- `doctor` 环境自检命令（只读、不启动浏览器）。
- 结果 JSON 落盘（每次 search 一份，作为稳定数据接口）。

### 修复
- Windows 控制台 GBK 编码导致中文/emoji 输出崩溃 → 启动时强制 UTF-8 stdio。
- 带 BOM 的 JSON 文件读取失败 → 统一 utf-8-sig。
- 历史批次分析串价（读 items 表最新价而非该批次观测快照）→ `load_items` 改用 observations 快照。
- 第 1 页有广告卡被跳过时误判为末页 → 末页判定改用 API 原始卡片数。
- 异常低价漏报（1 元占位价未被识别）→ 增加「低于 max(10, 中位价×20%)」的引流价判据，且风险商品不再混入捡漏候选。

## [0.1.0] - 2026-08-20

### 初始版本
- mtop 签名客户端（token 自动刷新、风控分类与退避）。
- Playwright 扫码登录 + Cookie 导入（`login --cookie-stdin`）。
- 多页搜索抓取（页间随机延迟、运行内去重、本地价格/地区过滤、排序提示）。
- 多维分析报告（价格统计/直方图/成色/信用/地区/时效/热度/风险/捡漏/结论）。
- SQLite 持久化（batches / items / observations）。
- 离线单元测试套件（解析/统计/报告/存储/翻页）。

### 实数据回归修复（2026-12-07 部署首采发现）
- **seller_id 加密格式适配**：闲鱼 2026 年底起 `seller_id` 下发 base64 加密串（如 `PkzrvcvE47C0tWS0MoeLyw==`），P1-2 的纯数字强校验导致整卡丢弃、搜索 0 条。seller_id 为展示字段非 URL 组件：改白名单净化（`^[0-9A-Za-z+/=]{1,64}$`，非法字符置 None 保卡）；item_id 维持纯数字强校验（进详情 URL 与主键）。新增 2 测试用例，90/90 全绿；真实抓取 60/60 解析恢复。

### 市场纯度分池（2026-12-07 新增，棣民骗子/引流分类学）
- analyze 报告新增「0. 市场纯度」节：关键词 token 过滤（芯片词中文别名/4070S↔SUPER 等价）+ 对数价格主峰锚定，四池分类——真货（行情样本）/ 低价引流（商家吸量：低价+高想要，非骗）/ 可疑骗子（半价+低信用+7日内新发）/ 杂讯（挂关键词配件服务）。
- 行情数字改用真货池口径；命中池全为低价虚拟物（中位<100元）或样本过薄时报告标 ⚠️ 不可信并给出改型号关键词建议。9 个新测试，全仓 100/100。
