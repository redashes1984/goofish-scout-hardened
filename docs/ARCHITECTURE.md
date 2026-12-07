# 架构说明

## 数据流

```
用户/Agent 说「帮我查 猫别墅 100元以内」
        │
        ▼
  xianyu.py CLI
        │
        ├─ doctor    环境自检（Python/依赖/浏览器/登录态）
        ├─ login     Playwright 扫码（一次性）→ storage_state.json（Cookie，仅本机）
        ▼
  spider.crawl() ──► MtopClient.request()  ──► h5api.m.goofish.com
        │                 │  sign = md5(token&t&appKey&data)
        │                 │  token = _m_h5_tk cookie（自动刷新重试）
        │                 ▼
        │              resultList（原始 JSON）
        ▼
  parser.parse_search_response() ──► Item（item_id/title/price/area/seller/credit/…）
        │
        ├─► store.save_batch()  → SQLite（batches / items / observations）
        └─► 结果 JSON 落盘（results/<批次>.json，稳定数据接口）
        │
        ▼
  analyze.render_report() ──► Markdown 报告（统计/直方图/成色/信用/地区/热度/风险/捡漏/结论）
        │
        ├─► trend / history / batches / export（趋势、价格历史、导出 CSV/JSON）
        └─► watch（周期抓取，只报告新增商品）
```

## 模块地图

| 模块 | 职责 | 定制点 |
|---|---|---|
| `scripts/common.py` | 常量、路径（`~/.xianyu-data`）、错误类型、`Item` 数据类 | 环境变量 `XIANYU_DATA_DIR` |
| `scripts/mtop.py` | mtop 签名 + HTTP 客户端；token 自动刷新；风控分类（RGV587/滑块/3xx→停止）；cookie 域白名单（仅 goofish.com）；只读接口白名单 `ALLOWED_APIS` | —（白名单外接口抛 PermissionError，不支持扩展） |
| `scripts/parser.py` | 搜索结果 → `Item` | **字段变动唯一入口** `item_from_card()` |
| `scripts/spider.py` | 翻页编排：随机延迟、退避重试、去重、本地过滤、末页判定 | `SORT_MAP` 排序映射 |
| `scripts/login.py` | 扫码登录 / Cookie 导入 / 凭证加载 | `--channel` 浏览器通道 |
| `scripts/store.py` | SQLite 持久化（批次快照语义） | — |
| `scripts/analyze.py` | 统计 + 报告渲染 | `ATTR_PATTERNS`、`risk_flags`、`deal_candidates` |
| `scripts/export.py` | CSV（utf-8-sig）/ JSON 导出 | `CSV_COLUMNS` |
| `scripts/doctor.py` | 只读环境自检 | — |
| `scripts/xianyu.py` | CLI 分发（9 个子命令） | — |

## 关键设计决策

1. **登录一次 + 纯 HTTP**：`login` 用 Playwright 打开可见浏览器让用户本人扫码，
   之后所有抓取都是普通 HTTP 请求（mtop 接口），速度快且不需要常驻浏览器。
2. **批次快照语义**：`observations` 表保存每个批次对每个商品的当时价格；
   分析历史批次读观测快照而非 items 表最新值，避免趋势串价。
3. **风控即停**：触发验证码/风控退避重试一次后停止并保留已抓数据，绝不绕行；
   接口返回任何 3xx 重定向同样按风控中断（客户端禁用重定向跟随）。
   页间 2–5 秒随机延迟（下限代码钳制 2.0s），同关键词冷却 600s 由代码强制，
   `watch` 间隔下限 30 分钟，`--pages` 上限 20、`--rows` 钳制 1–100。
4. **凭证隔离**：登录态只存 `~/.xianyu-data/storage_state.json`（当前用户权限），
   任何输出都不包含 Cookie；`login --cookie-stdin` 供无浏览器环境导入。
   Cookie 域白名单：非 goofish.com 域 cookie 一律丢弃，缺失 domain 规范化为
   `.goofish.com`，杜绝跨域泄漏。
5. **结果 JSON 即接口**：每次 search 落盘一份完整结果 JSON，外部系统无需
   依赖本仓库即可消费。
6. **外部文本消毒**：卖家标题/昵称/地区进入报告与 CSV 前统一消毒——CSV
   公式前缀（`=`/`+`/`-`/`@`/制表符）加单引号中和（OCSV），Markdown 表格
   单元格反斜杠转义元字符（`\ [ ] ( ) ! ` < > |`），item_id/seller_id 施加
   `^[0-9]+$` 白名单，不合规卡片直接丢弃。
7. **数据落盘权限**：数据目录及子目录 0700，全部写盘出口（结果 JSON、原始
   响应、报告、SQLite、导出 CSV/JSON）落盘后 0600。
