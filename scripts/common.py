"""Shared constants, paths, errors and helpers for the xianyu-search skill.

All persistent data (SQLite database, raw responses, reports, results and the
login state) lives under one user-private directory: `~/.xianyu-data` by
default, overridable with the `XIANYU_DATA_DIR` environment variable.  The
login state file contains cookies and is treated as a secret: this skill
never prints or transmits it.
"""

from __future__ import annotations

import json
import os
import random
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

XIANYU_HOME = "https://www.goofish.com"
ITEM_URL = "https://www.goofish.com/item?id={id}"
SELLER_URL = "https://www.goofish.com/user?userId={id}"

API_BASE = "https://h5api.m.goofish.com"
APP_KEY = "34839810"
SEARCH_API = "mtop.taobao.idlemtopsearch.pc.search"
API_VERSION = "1.0"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Cookie that appears only after a successful login.
LOGIN_COOKIE = "unb"

ROWS_PER_PAGE = 30
DEFAULT_PAGES = 3
MAX_PAGES = 20
DEFAULT_DELAY_RANGE = (2.0, 5.0)
MIN_DELAY_SECONDS = 2.0
MIN_PUNISH_BACKOFF_SECONDS = 30.0
MIN_ROWS = 1
MAX_ROWS = 100
PUNISH_BACKOFF_SECONDS = 60.0
MIN_WATCH_INTERVAL_SECONDS = 1800
KEYWORD_COOLDOWN_SECONDS = 600


class XianyuError(Exception):
    """Base error.  Messages are safe to show to the user."""


class NotLoggedInError(XianyuError):
    """No usable login state file."""


class SessionExpiredError(XianyuError):
    """The login session is no longer accepted."""


class RateLimitedError(XianyuError):
    """Xianyu risk control (slider/captcha/RGV587) rejected the request."""


class TokenError(XianyuError):
    """The mtop sign token could not be obtained or refreshed."""


class ParseError(XianyuError):
    """A response could not be parsed (site layout may have changed)."""


def ensure_private_dir(p: Path) -> Path:
    """Create *missing* directories with mode 0700; never chmod existing ones.

    Blast-radius policy (P1-b, star-audit round 2):

    - Only directories this call itself creates are tightened to 0700.
      Layers are created one by one so every *new* layer gets 0700 —
      ``mkdir(parents=True, mode=0o700)`` leaves intermediate directories at
      the umask default (typically 0755), which was the leak this closes.
    - An existing directory that is already private (``mode & 0o077 == 0``)
      is accepted silently (idempotent, no warnings on normal runs).
    - An existing directory with group/world bits gets a stderr warning and
      is NOT modified: shared locations (a data dir pointed at a team mount,
      ``/tmp``, …) are the operator's to fix; chmod-ing them from a CLI would
      break every other user of the path.
    - Sticky-bit directories (``/tmp`` style, mode 1777) are never touched.

    Best-effort like before: on read-only filesystems or platforms that
    ignore POSIX modes the errors are swallowed so the CLI keeps working.
    """
    p = Path(p)
    # Walk up collecting the missing chain (leaf -> … -> first existing).
    missing: list[Path] = []
    cur = p
    while True:
        try:
            os.lstat(cur)
            break
        except FileNotFoundError:
            parent = cur.parent
            if parent == cur:  # filesystem root must exist; stop climbing
                break
            missing.append(cur)
            cur = parent
        except OSError:  # e.g. ENOTDIR in the chain: give up creating
            break
    created: set[Path] = set()
    for d in reversed(missing):  # shallowest first
        try:
            os.mkdir(d, 0o700)
            created.add(d)
        except FileExistsError:
            pass  # race: somebody created it between lstat and mkdir
        except OSError:
            break  # read-only fs / parent perms: best-effort, keep going down
        else:
            # mkdir()'s mode is masked by the umask; re-assert on the dir we
            # just created (never on pre-existing dirs).
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
    if p in created:
        return p  # freshly created by us: already 0700
    try:
        mode = os.stat(p).st_mode
    except OSError:
        return p
    if os.name == "nt":
        return p  # POSIX mode bits are advisory on Windows: no warns, no ops
    if mode & stat.S_ISVTX:
        log(f"警告：目录 {p} 带粘滞位（{oct(mode & 0o7777)}），按策略不做任何权限修改")
        return p
    if mode & 0o077 == 0:
        return p  # already private
    log(
        f"警告：已存在目录 {p} 权限过宽（{oct(mode & 0o777)}），本工具不修改已存在目录权限；"
        "请运维收紧为 700（部署红线 4 的数据目录）"
    )
    return p


def ensure_within_data_dir(path: Path | str, label: str = "路径") -> Path:
    """Fail-closed check (P1-b): a CLI output/state path must live inside
    the data dir (部署红线 4, now enforced in code, not just documented).

    Resolves the argument with realpath (symlinks included) and requires it
    strictly under ``data_dir()``.  Anything else raises XianyuError, which
    the CLI contract renders as stdout ``{"ok": false, ..., "error_type":
    "XianyuError"}`` with exit code 2 (same path as the cooldown refusal).
    """
    root = Path(os.path.realpath(data_dir()))
    p = Path(path)
    if not p.is_absolute():
        p = Path.cwd() / p
    rp = Path(os.path.realpath(p))
    nroot, nrw = os.path.normcase(str(root)), os.path.normcase(str(rp))
    if nrw == nroot or not nrw.startswith(nroot + os.sep):
        raise XianyuError(
            f"{label} 指向数据目录之外：{path}（解析后 {rp}）；"
            f"部署红线 4 要求所有产物/登录态路径位于 {root} 内，请改用数据目录内路径"
        )
    return rp


def data_dir() -> Path:
    root = Path(os.environ.get("XIANYU_DATA_DIR") or (Path.home() / ".xianyu-data"))
    return ensure_private_dir(root)


def default_state_path() -> Path:
    return Path(os.environ.get("XIANYU_STATE") or (data_dir() / "storage_state.json"))


def db_path() -> Path:
    return data_dir() / "xianyu.db"


def results_dir() -> Path:
    return ensure_private_dir(data_dir() / "results")


def raw_dir() -> Path:
    return ensure_private_dir(data_dir() / "raw")


def load_json(path: Path | str) -> Any:
    # utf-8-sig tolerates a BOM written by editors/PowerShell on Windows.
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _open_tmp_exclusive(path: Path) -> tuple[Path, int]:
    """Create a collision-safe temp file next to `path`, opened 0600.

    O_CREAT|O_EXCL (P2): a pre-planted symlink / stale tmp at the predictable
    ``<name>.tmp`` path is refused instead of written through; on collision
    we retry with a random suffix (up to 3 attempts).
    """
    last: OSError | None = None
    for attempt in range(3):
        suffix = ".tmp" if attempt == 0 else f".tmp.{os.getpid()}.{os.urandom(4).hex()}"
        cand = path.with_name(path.name + suffix)
        try:
            return cand, os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            last = exc
    raise XianyuError(
        f"无法为 {path} 创建安全临时文件（同名 tmp 被占用，疑似符号链接预置攻击）：{last}"
    )


def dump_json_atomic(path: Path | str, obj: Any) -> None:
    """Atomically write JSON with 0600 permissions from the moment of creation.

    The temp file is created via ``_open_tmp_exclusive`` (os.open with
    O_CREAT|O_EXCL at 0600, P1-6 + P2) so there is no window where it is
    group/world-readable and no write-through of a planted symlink; the
    final file is protected after the rename so every JSON on-disk export
    inherits the permission.
    """
    path = Path(path)
    ensure_private_dir(path.parent)
    tmp, fd = _open_tmp_exclusive(path)
    payload = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    protect_file(path)


def write_bytes_private(path: Path | str, payload: bytes) -> Path:
    """Write bytes to `path` with the file created at 0600 (P1-c).

    ``os.open(..., 0o600)`` fixes the permission at creation time, closing
    the write-then-chmod window where a fresh file briefly inherits the umask
    (commonly 0644).  Parent directories are created private-first via
    ensure_private_dir.  protect_file re-asserts afterwards (advisory on
    Windows, idempotent on POSIX).
    """
    path = Path(path)
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
    except BaseException:
        protect_file(path)  # partial file must not stay world-readable
        raise
    protect_file(path)
    return path


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def timestamp_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def slugify(text: str, max_len: int = 24) -> str:
    out = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in text)
    out = out.strip("_") or "query"
    return out[:max_len]


def sleep_jitter(lo: float, hi: float) -> None:
    time.sleep(random.uniform(lo, hi))


def protect_file(path: Path | str) -> None:
    """Restrict a file to the current user where the platform supports it."""
    path = Path(path)
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME", "CURRENT_USER")
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True,
                check=False,
            )
        else:
            os.chmod(path, 0o600)
    except OSError:
        pass


def force_utf8_stdio() -> None:
    """Reconfigure stdio to UTF-8 so Chinese/emoji survive Windows pipes.

    The Windows console/pipes default to the legacy locale encoding (GBK),
    which crashes or garbles Chinese output.  Call this at program start.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def emit_json(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def fmt_price(v: float | None) -> str:
    if v is None:
        return "-"
    if abs(v) >= 100:
        return f"{v:,.0f}"
    return f"{v:.2f}"


@dataclass
class Item:
    """One normalized Xianyu listing."""

    item_id: str
    title: str
    price: float
    area: str | None = None
    seller: str | None = None
    seller_id: str | None = None
    pic_url: str | None = None
    credit_level: int | None = None
    condition: str | None = None  # "全新" | "二手" | None (未知)
    free_ship: bool = False
    publish_time: str | None = None  # YYYY-MM-DD
    want_num: int | None = None
    tags: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return ITEM_URL.format(id=self.item_id)

    @property
    def seller_url(self) -> str | None:
        return SELLER_URL.format(id=self.seller_id) if self.seller_id else None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["url"] = self.url
        d["seller_url"] = self.seller_url
        return d
