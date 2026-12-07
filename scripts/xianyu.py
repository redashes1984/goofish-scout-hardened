"""Unified CLI for the xianyu-search skill.

    python scripts/xianyu.py COMMAND --help

Commands: doctor, login, search, analyze, trend, history, batches, export, watch.
See references/api_reference.md for the full contract.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from datetime import date
from pathlib import Path
from statistics import median

if __package__:
    from . import doctor as doctor_mod
    from . import login as login_mod
    from .analyze import (
        describe, escape_md, key_tokens, market_split, render_compare,
        render_report, spec_summary,
    )
    from .common import (
        DEFAULT_DELAY_RANGE,
        KEYWORD_COOLDOWN_SECONDS,
        MAX_PAGES,
        MAX_ROWS,
        MIN_DELAY_SECONDS,
        MIN_PUNISH_BACKOFF_SECONDS,
        MIN_ROWS,
        MIN_WATCH_INTERVAL_SECONDS,
        PUNISH_BACKOFF_SECONDS,
        ROWS_PER_PAGE,
        Item,
        XianyuError,
        db_path,
        default_state_path,
        dump_json_atomic,
        emit_json,
        ensure_within_data_dir,
        fmt_price,
        force_utf8_stdio,
        load_json,
        log,
        now_iso,
        raw_dir,
        results_dir,
        slugify,
        timestamp_slug,
        write_bytes_private,
    )
    from .export import write_items_csv, write_items_json, write_trend_csv
    from .login import load_cookies
    from .mtop import MtopClient
    from .spider import crawl, resolve_sort
    from .store import (
        connect,
        get_batch,
        get_last_run_ts,
        item_history,
        latest_batch_id,
        list_batches,
        load_items,
        save_batch,
        seen_item_ids,
    )
else:
    import doctor as doctor_mod
    import login as login_mod
    from analyze import (
        describe, escape_md, key_tokens, market_split, render_compare,
        render_report, spec_summary,
    )
    from common import (
        DEFAULT_DELAY_RANGE,
        KEYWORD_COOLDOWN_SECONDS,
        MAX_PAGES,
        MAX_ROWS,
        MIN_DELAY_SECONDS,
        MIN_PUNISH_BACKOFF_SECONDS,
        MIN_ROWS,
        MIN_WATCH_INTERVAL_SECONDS,
        PUNISH_BACKOFF_SECONDS,
        ROWS_PER_PAGE,
        Item,
        XianyuError,
        db_path,
        default_state_path,
        dump_json_atomic,
        emit_json,
        ensure_within_data_dir,
        fmt_price,
        force_utf8_stdio,
        load_json,
        log,
        now_iso,
        raw_dir,
        results_dir,
        slugify,
        timestamp_slug,
        write_bytes_private,
    )
    from export import write_items_csv, write_items_json, write_trend_csv
    from login import load_cookies
    from mtop import MtopClient
    from spider import crawl, resolve_sort
    from store import (
        connect,
        get_batch,
        get_last_run_ts,
        item_history,
        latest_batch_id,
        list_batches,
        load_items,
        save_batch,
        seen_item_ids,
    )

_ITEM_FIELDS = {f.name for f in dataclasses.fields(Item)}


def _items_from_dicts(dicts: list[dict]) -> list[Item]:
    return [Item(**{k: v for k, v in d.items() if k in _ITEM_FIELDS}) for d in dicts]


def _open_conn():
    return connect()


def _clamp_rows(n: int) -> int:
    """Hard-clamp --rows into [1, 100] (P1-4: audit floor/ceiling)."""
    return max(MIN_ROWS, min(int(n), MAX_ROWS))


def _validated_state_path(args: argparse.Namespace) -> Path:
    """--state must live inside the data dir (P1-b, 部署红线 4, fail-closed).

    Validated before any credential file is read or written; the default
    path (data_dir()/storage_state.json) trivially passes.
    """
    sp = Path(args.state) if getattr(args, "state", None) else default_state_path()
    return ensure_within_data_dir(sp, "--state")


def _enforce_keyword_cooldown(
    conn, keyword: str, min_gap: float = KEYWORD_COOLDOWN_SECONDS,
    now: float | None = None,
) -> None:
    """Refuse a same-keyword re-run inside the cooldown window (P1-4).

    Raises XianyuError (CLI contract: stdout JSON {ok:false,...}, exit 2)
    when batches.created_at for this keyword is younger than `min_gap`
    seconds.  A keyword never crawled before passes.
    """
    last = get_last_run_ts(conn, keyword)
    if last is None:
        return
    elapsed = (time.time() if now is None else now) - last
    if elapsed < min_gap:
        raise XianyuError(
            f"关键词 {keyword!r} 冷却中：距上次抓取仅 {elapsed:.0f}s，"
            f"同关键词最少间隔 {min_gap:.0f}s（10 分钟），请稍后再试"
        )


# ------------------------------------------------------------------ search

def cmd_search(args: argparse.Namespace) -> int:
    # Keyword cooldown first (P1-4): a same-keyword run younger than 600s is
    # refused before touching credentials or the network.
    conn = _open_conn()
    try:
        _enforce_keyword_cooldown(conn, args.keyword)
    finally:
        conn.close()
    state_path = _validated_state_path(args)
    cookies = load_cookies(state_path)  # raises NotLoggedInError with guidance
    sort_field, sort_value = resolve_sort(args.sort)
    # P1-4: page delay may be relaxed upward but never below 2.0s.
    delay = (
        max(MIN_DELAY_SECONDS, args.delay_min if args.delay_min is not None else DEFAULT_DELAY_RANGE[0]),
        max(MIN_DELAY_SECONDS, args.delay_max if args.delay_max is not None else DEFAULT_DELAY_RANGE[1]),
    )
    if delay[1] < delay[0]:
        delay = (delay[1], delay[0])
    punish_backoff = max(MIN_PUNISH_BACKOFF_SECONDS, args.punish_backoff)
    rows = _clamp_rows(args.rows)

    if args.dump_raw:
        slug = slugify(args.keyword)

        def on_raw(page: int, raw: dict) -> None:
            dump_json_atomic(raw_dir() / f"{slug}_{timestamp_slug()}_p{page}.json", raw)

    else:
        on_raw = None

    client = MtopClient(cookies)
    try:
        summary = crawl(
            client,
            args.keyword,
            args.pages,
            rows=rows,
            min_price=args.min_price,
            max_price=args.max_price,
            location=args.location,
            sort_field=sort_field,
            sort_value=sort_value,
            delay=delay,
            punish_backoff=punish_backoff,
            on_raw=on_raw,
            quiet=args.quiet,
        )
    finally:
        client.close()

    batch_id = f"{slugify(args.keyword)}_{timestamp_slug()}"
    if not args.no_store:
        conn = _open_conn()
        try:
            save_batch(
                conn,
                batch_id,
                args.keyword,
                summary.items,
                pages=summary.pages_done,
                partial=summary.partial,
                min_price=args.min_price,
                max_price=args.max_price,
                location=args.location,
                note=args.note or "",
            )
        finally:
            conn.close()

    # P1-b (红线 4, code-enforced): --out must stay inside the data dir.
    out_path = (
        ensure_within_data_dir(args.out, "--out")
        if args.out
        else results_dir() / f"{batch_id}.json"
    )
    payload = {
        "ok": summary.error is None,
        "keyword": args.keyword,
        "batch_id": batch_id,
        "count": summary.item_count,
        "pages_scraped": summary.pages_done,
        "pages_requested": summary.pages_requested,
        "partial": summary.partial,
        "error": summary.error,
        "error_type": summary.error_type,
        "filters": {
            "min_price": args.min_price,
            "max_price": args.max_price,
            "location": args.location,
            "sort": args.sort,
        },
        "items": [it.to_dict() for it in summary.items],
    }
    dump_json_atomic(out_path, payload)

    if args.json:
        emit_json(payload)
    else:
        if summary.error_type == "SessionExpiredError":
            print("❌ 登录已失效，请重新运行 login 扫码登录")
        elif summary.error_type == "RateLimitedError":
            print("⚠️ 触发风控，本次只拿到部分数据（建议冷却 30 分钟以上再试）")
        elif summary.partial:
            print(f"⚠️ 不完整抓取：{summary.error}")
        print(f"关键词：{args.keyword}")
        print(
            f"批次：{batch_id} · 完成 {summary.pages_done}/{summary.pages_requested} 页 · "
            f"商品 {summary.item_count} 条"
        )
        print(f"结果文件：{out_path}")
        if summary.item_count:
            print(f"下一步：运行 `xianyu.py analyze \"{args.keyword}\"` 生成分析报告")
    return 0


# ----------------------------------------------------------------- analyze

def cmd_analyze(args: argparse.Namespace) -> int:
    prev_stats = None
    if args.json_file:
        data = load_json(args.json_file)
        raw_items = data.get("items", data) if isinstance(data, dict) else data
        items = _items_from_dicts(raw_items)
        keyword = args.keyword or "导入数据"
        meta: dict = {}
    else:
        conn = _open_conn()
        try:
            batch = None
            if args.batch:
                batch = get_batch(conn, args.batch)
                if batch is None:
                    raise XianyuError(f"批次不存在：{args.batch}")
            else:
                if not args.keyword:
                    raise XianyuError("需要关键词或 --batch/--json-file")
                batch_id = latest_batch_id(conn, args.keyword)
                if batch_id is None:
                    raise XianyuError(
                        f"本地没有关键词 {args.keyword!r} 的抓取记录，请先 search"
                    )
                batch = get_batch(conn, batch_id)
            assert batch is not None
            keyword = batch["keyword"]
            rows = load_items(
                conn,
                batch_id=batch["id"],
                min_price=args.min_price,
                max_price=args.max_price,
            )
            prev = conn.execute(
                "SELECT id FROM batches WHERE keyword=? AND id<>? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (keyword, batch["id"]),
            ).fetchone()
            if prev is not None:
                prev_rows = load_items(conn, batch_id=prev["id"])
                prev_stats = describe([r["price"] for r in prev_rows])
        finally:
            conn.close()
        items = _items_from_dicts(rows)
        meta = {**batch, "batch_id": batch["id"]}

    report = render_report(keyword, items, meta=meta, bins=args.bins, prev_stats=prev_stats)
    # P1-b: --out confined to the data dir; P1-c: the report embeds crawled
    # (untrusted) data, so it is created 0600 up front — no write-then-chmod
    # window, parent dirs private-first.
    out_path = (
        ensure_within_data_dir(args.out, "--out")
        if args.out
        else results_dir() / f"report_{slugify(keyword)}_{timestamp_slug()}.md"
    )
    write_bytes_private(out_path, report.encode("utf-8"))

    if args.json:
        emit_json({"ok": True, "keyword": keyword, "report_path": str(out_path), "count": len(items)})
    elif args.quiet:
        print(out_path)
    else:
        print(report)
        print(f"\n> 报告已保存：{out_path}")
    return 0


# ------------------------------------------------------------------ compare

FAMILIES_PATH = Path(__file__).resolve().parents[1] / "data" / "families.json"


def cmd_compare(args: argparse.Namespace) -> int:
    """Chip-family cross-generation market: fetch per model, split pools, rank value."""
    fams = json.loads(FAMILIES_PATH.read_text(encoding="utf-8"))
    fam = fams.get(args.family)
    if fam is None:
        raise XianyuError(f"家族 {args.family!r} 不存在，可选：{'、'.join(fams)}")
    rows: list[dict] = []
    for gen in fam["generations"]:
        for model in gen["models"]:
            conn = _open_conn()
            try:
                batch_id = latest_batch_id(conn, model)
                age_days = None
                if batch_id:
                    batch = get_batch(conn, batch_id)
                    created = (batch or {}).get("created_at", "")[:10]
                    if batch and batch.get("item_count"):
                        age_days = (date.today() - date.fromisoformat(created)).days if created else None
                if batch_id is None or age_days is None or age_days > args.max_age:
                    conn.close()
                    conn = None
                    print(f"[采集] {model}（{gen['gen']}）", file=sys.stderr)
                    cmd_search(argparse.Namespace(
                        keyword=model, pages=args.pages, rows=ROWS_PER_PAGE,
                        min_price=None, max_price=None, location=None,
                        sort="default", state=args.state,
                        delay_min=None, delay_max=None,
                        punish_backoff=PUNISH_BACKOFF_SECONDS,
                        dump_raw=False, no_store=False,
                        note=f"compare:{args.family}", out=None,
                        json=False, quiet=True))
                    time.sleep(args.gap)
                    conn = _open_conn()
                    batch_id = latest_batch_id(conn, model)
                rows_data = (load_items(conn, batch_id=batch_id,
                                        min_price=args.min_price,
                                        max_price=args.max_price)
                             if batch_id else [])
            finally:
                if conn is not None:
                    conn.close()
            items = _items_from_dicts(rows_data)
            sp = market_split(items, tokens=key_tokens(model))
            prices = [it.price for it in sp["genuine"] if it.price]
            rows.append({
                "gen": gen["gen"], "score": gen["score"], "model": model,
                "count": len(prices), "thin": sp["thin"] or len(prices) < 10,
                "median": median(prices) if prices else None,
                "specs": spec_summary(sp["genuine"]),
            })
    print(render_compare(fam["label"], rows))
    return 0


# ------------------------------------------------------------------- trend

def cmd_trend(args: argparse.Namespace) -> int:
    conn = _open_conn()
    try:
        batches = list_batches(conn, args.keyword, limit=args.last)
        if not batches:
            raise XianyuError(f"本地没有关键词 {args.keyword!r} 的抓取记录")
        batches = list(reversed(batches))  # chronological
        stats_rows = []
        prev = None
        for b in batches:
            rows = load_items(conn, batch_id=b["id"])
            s = describe([r["price"] for r in rows])
            delta = ""
            if prev is not None and s["median"] is not None and prev["median"]:
                pct = (s["median"] - prev["median"]) / prev["median"] * 100
                delta = f"{'+' if pct >= 0 else ''}{pct:.0f}%"
            stats_rows.append(
                [
                    b["created_at"][:16],
                    b["id"],
                    str(s["count"]),
                    fmt_price(s["min"]),
                    fmt_price(s["median"]),
                    fmt_price(s["max"]),
                    delta,
                    "部分" if b["partial"] else "完整",
                ]
            )
            prev = s
    finally:
        conn.close()

    header = "| 时间 | 批次 | 数量 | 最低 | 中位 | 最高 | 中位变化 | 状态 |\n|---|---|---|---|---|---|---|---|"
    table = "\n".join("| " + " | ".join(r) + " |" for r in stats_rows)
    # Keyword is CLI text shown as a Markdown heading: escape it (P1-a
    # closure for the other Markdown-emitting commands; every cell above is
    # code-generated — batch ids are slugify-sanitized, stats are numeric).
    text = f"# {escape_md(args.keyword)} 行情趋势\n\n{header}\n{table}\n"
    if args.json:
        emit_json({"ok": True, "keyword": args.keyword, "rows": stats_rows})
    else:
        print(text)
    return 0


# ----------------------------------------------------------------- history

def cmd_history(args: argparse.Namespace) -> int:
    conn = _open_conn()
    try:
        rows = item_history(conn, args.query)
    finally:
        conn.close()
    if not rows:
        raise XianyuError(f"没有找到 {args.query!r} 相关的历史记录")
    items = [
        [
            r["crawled_at"][:16],
            r["batch_id"],
            escape_md((r["title"] or "")[:36]).replace("\n", " ").replace("\r", " "),
            fmt_price(r["price"]),
        ]
        for r in rows
    ]
    text = (
        f"# {escape_md(args.query)} 价格历史\n\n"
        "| 时间 | 批次 | 标题 | 价格 |\n|---|---|---|---|\n"
        + "\n".join("| " + " | ".join(i) + " |" for i in items)
        + "\n"
    )
    if args.json:
        emit_json({"ok": True, "rows": rows})
    else:
        print(text)
    return 0


# ----------------------------------------------------------------- batches

def cmd_batches(args: argparse.Namespace) -> int:
    conn = _open_conn()
    try:
        rows = list_batches(conn, args.keyword, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        emit_json({"ok": True, "batches": rows})
        return 0
    if not rows:
        print("暂无抓取记录。")
        return 0
    table = [
        [r["created_at"][:16], r["id"], r["keyword"], str(r["item_count"]),
         str(r["pages"]), "部分" if r["partial"] else "完整", r.get("note") or ""]
        for r in rows
    ]
    print("| 时间 | 批次 | 关键词 | 商品数 | 页数 | 状态 | 备注 |")
    print("|---|---|---|---|---|---|---|")
    for row in table:
        print("| " + " | ".join(escape_md(str(c)).replace("\n", " ") for c in row) + " |")
    return 0


# ------------------------------------------------------------------ export

def cmd_export(args: argparse.Namespace) -> int:
    # P1-b (红线 4): every export target is confined to the data dir before
    # the database is even opened; trend and item exports share the check.
    csv_path = ensure_within_data_dir(args.csv, "--csv") if args.csv else None
    json_path = ensure_within_data_dir(args.json, "--json") if args.json else None
    out_path = ensure_within_data_dir(args.out, "--out") if args.out else None
    conn = _open_conn()
    try:
        if args.trend:
            batches = list_batches(conn, args.keyword, limit=args.last)
            rows = []
            for b in reversed(batches):
                items = load_items(conn, batch_id=b["id"])
                s = describe([r["price"] for r in items])
                rows.append(
                    {
                        "time": b["created_at"],
                        "batch_id": b["id"],
                        "keyword": b["keyword"],
                        "count": s["count"],
                        "min": s["min"],
                        "median": s["median"],
                        "max": s["max"],
                        "mean": s["mean"],
                        "p25": s["p25"],
                        "p75": s["p75"],
                    }
                )
        else:
            batch = None
            if args.batch:
                batch = get_batch(conn, args.batch)
                if batch is None:
                    raise XianyuError(f"批次不存在：{args.batch}")
            else:
                if not args.keyword:
                    raise XianyuError("需要关键词或 --batch")
                batch_id = latest_batch_id(conn, args.keyword)
                if batch_id is None:
                    raise XianyuError(f"本地没有关键词 {args.keyword!r} 的抓取记录")
                batch = get_batch(conn, batch_id)
            assert batch is not None
            rows = load_items(conn, batch_id=batch["id"])
    finally:
        conn.close()

    if args.trend:
        if csv_path:
            # P1-c: trend CSV goes through the same protected exit as item
            # CSV (0600 at creation + CSV-injection neutralization).
            write_trend_csv(csv_path, rows)
            print(f"CSV 已导出：{csv_path}")
        else:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    base = slugify(args.keyword or args.batch)
    if csv_path:
        write_items_csv(csv_path, rows)
        print(f"CSV 已导出：{csv_path}")
    if json_path:
        write_items_json(json_path, rows)
        print(f"JSON 已导出：{json_path}")
    if not csv_path and not json_path:
        # P1-d (红线 4): the no-argument default lands in 数据目录/results/
        # — never the CWD, so产物 cannot leak into project dirs.
        out = out_path if out_path else results_dir() / f"{base}_items.csv"
        write_items_csv(out, rows)
        print(f"CSV 已导出：{out}")
    return 0


# ------------------------------------------------------------------- watch

def cmd_watch(args: argparse.Namespace) -> int:
    interval = max(args.interval, MIN_WATCH_INTERVAL_SECONDS)
    if args.interval < MIN_WATCH_INTERVAL_SECONDS:
        log(f"间隔已提升到最小值 {MIN_WATCH_INTERVAL_SECONDS}s（30 分钟），避免触发风控")
    state_path = _validated_state_path(args)
    cookies = load_cookies(state_path)
    runs = 0
    while args.max_runs is None or runs < args.max_runs:
        runs += 1
        log(f"第 {runs} 轮抓取…")
        client = MtopClient(cookies)
        conn = _open_conn()
        try:
            seen = seen_item_ids(conn)
            summary = crawl(
                client,
                args.keyword,
                args.pages,
                rows=_clamp_rows(args.rows),
                min_price=args.min_price,
                max_price=args.max_price,
                location=args.location,
                quiet=True,
            )
            batch_id = f"{slugify(args.keyword)}_{timestamp_slug()}"
            save_batch(
                conn,
                batch_id,
                args.keyword,
                summary.items,
                pages=summary.pages_done,
                partial=summary.partial,
                min_price=args.min_price,
                max_price=args.max_price,
                location=args.location,
            )
        finally:
            client.close()
            conn.close()
        new_items = [it for it in summary.items if it.item_id not in seen]
        payload = {
            "ok": summary.error is None,
            "run": runs,
            "keyword": args.keyword,
            "batch_id": batch_id,
            "count": summary.item_count,
            "new_count": len(new_items),
            "new_items": [it.to_dict() for it in new_items],
            "error": summary.error,
            "error_type": summary.error_type,
        }
        if args.json:
            emit_json(payload)
        else:
            print(f"[{time.strftime('%H:%M:%S')}] {args.keyword}："
                  f"抓到 {summary.item_count} 条，新增 {len(new_items)} 条")
            for it in new_items[:20]:
                print(f"  · {fmt_price(it.price)} {it.title[:50]} ({it.url})")
        if args.max_runs is None or runs < args.max_runs:
            log(f"等待 {interval // 60} 分钟后进行下一轮（Ctrl+C 退出）")
            time.sleep(interval)
    return 0


# ------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xianyu.py", description="闲鱼数据抓取与分析 CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="环境自检（不联网、不启动浏览器）")

    p = sub.add_parser("login", help="扫码登录（一次性，需要浏览器）")
    p.add_argument("--state", default=None)
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--channel", default=None)
    p.add_argument("--cookie-stdin", action="store_true")
    p.add_argument("--quiet", action="store_true")

    p = sub.add_parser("search", help="按关键词抓取搜索列表")
    p.add_argument("keyword")
    p.add_argument("--pages", "-p", type=int, default=3, help=f"页数（默认 3，上限 {MAX_PAGES}）")
    p.add_argument("--rows", type=int, default=ROWS_PER_PAGE)
    p.add_argument("--min-price", type=float, default=None)
    p.add_argument("--max-price", type=float, default=None)
    p.add_argument("--location", default=None, help="地区子串过滤，如 上海")
    p.add_argument("--sort", default="default", choices=["default", "time", "price-asc", "price-desc"])
    p.add_argument("--state", default=None)
    p.add_argument("--delay-min", type=float, default=None)
    p.add_argument("--delay-max", type=float, default=None)
    p.add_argument("--punish-backoff", type=float, default=PUNISH_BACKOFF_SECONDS)
    p.add_argument("--dump-raw", action="store_true", help="保存每页原始响应到数据目录 raw/")
    p.add_argument("--no-store", action="store_true", help="不入库，只写结果 JSON")
    p.add_argument("--note", default="")
    p.add_argument("--out", default=None, help="结果 JSON 输出路径")
    p.add_argument("--json", action="store_true", help="stdout 输出机器可读 JSON")
    p.add_argument("--quiet", action="store_true")

    p = sub.add_parser("analyze", help="生成行情分析报告")
    p.add_argument("keyword", nargs="?", default=None)
    p.add_argument("--batch", default=None)
    p.add_argument("--json-file", default=None, help="直接分析一个结果 JSON 文件")
    p.add_argument("--min-price", type=float, default=None)
    p.add_argument("--max-price", type=float, default=None)
    p.add_argument("--bins", type=int, default=10)
    p.add_argument("--out", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--quiet", action="store_true")

    p = sub.add_parser("compare", help="芯片家族跨代性价比矩阵（自动补采各代表型号）")
    p.add_argument("family", help=f"家族 id，见 {FAMILIES_PATH.name}（如 snapdragon-8）")
    p.add_argument("--pages", "-p", type=int, default=1, help="每型号补采页数（默认 1）")
    p.add_argument("--max-age", type=int, default=3, help="批次保鲜天数，超龄补采（默认 3）")
    p.add_argument("--gap", type=float, default=8.0, help="型号间采集间隔秒（默认 8，勿调低）")
    p.add_argument("--min-price", type=float, default=None)
    p.add_argument("--max-price", type=float, default=None)
    p.add_argument("--state", default=None)

    p = sub.add_parser("trend", help="多批次行情趋势")
    p.add_argument("keyword")
    p.add_argument("--last", type=int, default=10)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("history", help="单商品跨批次价格历史")
    p.add_argument("query", help="item_id 或标题片段")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("batches", help="列出抓取批次")
    p.add_argument("keyword", nargs="?", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("export", help="导出商品明细 / 趋势")
    p.add_argument("keyword", nargs="?", default=None)
    p.add_argument("--batch", default=None)
    p.add_argument("--csv", default=None)
    p.add_argument("--json", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--trend", action="store_true")
    p.add_argument("--last", type=int, default=10)

    p = sub.add_parser("watch", help="周期性抓取并报告新增商品")
    p.add_argument("keyword")
    p.add_argument("--interval", type=int, default=MIN_WATCH_INTERVAL_SECONDS)
    p.add_argument("--max-runs", type=int, default=None)
    p.add_argument("--pages", "-p", type=int, default=1)
    p.add_argument("--rows", type=int, default=ROWS_PER_PAGE)
    p.add_argument("--min-price", type=float, default=None)
    p.add_argument("--max-price", type=float, default=None)
    p.add_argument("--location", default=None)
    p.add_argument("--state", default=None)
    p.add_argument("--json", action="store_true")

    return parser


COMMANDS = {
    "doctor": doctor_mod.run,
    "login": login_mod.run,
    "search": cmd_search,
    "analyze": cmd_analyze,
    "compare": cmd_compare,
    "trend": cmd_trend,
    "history": cmd_history,
    "batches": cmd_batches,
    "export": cmd_export,
    "watch": cmd_watch,
}


def main(argv: list[str] | None = None) -> int:
    force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except XianyuError as exc:
        emit_json({"ok": False, "error": str(exc), "error_type": type(exc).__name__})
        return 2
    except KeyboardInterrupt:
        emit_json({"ok": False, "error": "已取消", "error_type": "KeyboardInterrupt"})
        return 130
    except ValueError as exc:
        emit_json({"ok": False, "error": str(exc), "error_type": "ValueError"})
        return 2


if __name__ == "__main__":
    sys.exit(main())
