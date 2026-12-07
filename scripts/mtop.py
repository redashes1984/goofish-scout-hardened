"""mtop protocol signing and HTTP client for Xianyu's web search API.

Signing follows the standard mtop scheme:

    sign = md5(f"{token}&{t}&{appKey}&{data}")

where `token` is the part of the `_m_h5_tk` cookie before the first
underscore.  The server may refresh that cookie on any response, so the
client reads it from the cookie jar on every request and retries once when
the server reports a token error.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

import httpx

if __package__:
    from .common import (
        API_BASE,
        APP_KEY,
        SEARCH_API,
        USER_AGENT,
        XIANYU_HOME,
        ParseError,
        RateLimitedError,
        SessionExpiredError,
        TokenError,
        XianyuError,
        log,
    )
else:
    from common import (
        API_BASE,
        APP_KEY,
        SEARCH_API,
        USER_AGENT,
        XIANYU_HOME,
        ParseError,
        RateLimitedError,
        SessionExpiredError,
        TokenError,
        XianyuError,
        log,
    )

# Read-only allowlist: this fork only ever calls the search API.  Anything
# else (item detail, chat, trade endpoints…) is refused at the client, so
# "read-only search" is a code invariant, not a documentation convention.
ALLOWED_APIS: frozenset[str] = frozenset({SEARCH_API})

# API version goes into the request URL path f"/h5/{api}/{version}/": keep it
# to digits and dots so it can never carry path traversal (P2).
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")


def _safe_cookie_domain(domain: str | None) -> str | None:
    """Return a goofish.com-scoped cookie domain, or None to drop the cookie.

    Hardening (P1-1): a cookie stored without a domain is host-agnostic in
    httpx and leaks to *any* host on a cross-site redirect.  Empty/missing
    domains are therefore normalized to ".goofish.com" (matching the import
    behaviour in login.py), and any domain outside the goofish.com suffix
    allowlist is rejected outright.
    """
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return ".goofish.com"
    if d == "goofish.com" or d.endswith(".goofish.com"):
        return "." + d
    return None


def mtop_sign(token: str, t: str, app_key: str, data: str) -> str:
    return hashlib.md5(f"{token}&{t}&{app_key}&{data}".encode()).hexdigest()


class MtopClient:
    """One HTTP session against h5api.m.goofish.com with login cookies."""

    def __init__(self, cookies: list[dict[str, str]], timeout: float = 20.0):
        jar = httpx.Cookies()
        dropped = 0
        for c in cookies:
            # Keep domain/path so a refreshed _m_h5_tk replaces the old
            # cookie instead of coexisting with it (which would raise
            # httpx.CookieConflict on the next request).  Domains are
            # normalized to the goofish.com scope; off-site cookies are
            # dropped, never silently accepted.
            domain = _safe_cookie_domain(c.get("domain"))
            if domain is None:
                dropped += 1
                continue
            jar.set(
                c.get("name", ""),
                c.get("value", ""),
                domain=domain,
                path=c.get("path") or "/",
            )
        if dropped:
            log(f"已丢弃 {dropped} 个 domain 不在 goofish.com 白名单内的 cookie")
        self._client = httpx.Client(
            base_url=API_BASE,
            cookies=jar,
            headers={
                "user-agent": USER_AGENT,
                "origin": XIANYU_HOME,
                "referer": XIANYU_HOME + "/",
                "content-type": "application/x-www-form-urlencoded",
                "accept": "application/json, text/plain, */*",
            },
            timeout=timeout,
            # The mtop API never legitimately redirects; following 3xx would
            # hand login cookies to a redirect target.  A 3xx is treated as
            # risk control and aborts the run.
            follow_redirects=False,
            # P2, closing 部署红线 1 on the code side: without trust_env the
            # client ignores HTTP(S)_PROXY / NO_PROXY / SSL_CERT_FILE env
            # vars, so a hostile environment cannot relay (and inspect) our
            # credentialed traffic through a "proxy".  Outbound targets stay
            # exactly base_url (h5api.m.goofish.com); proxy enforcement at
            # the network layer is ops' job, the code must not amplify it.
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "MtopClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _token(self) -> str:
        hits = [ck for ck in self._client.cookies.jar if ck.name == "_m_h5_tk"]
        if not hits:
            return ""
        # Prefer the most specific .goofish.com cookie when duplicates exist.
        hits.sort(
            key=lambda ck: ((ck.domain or "").endswith("goofish.com"), len(ck.domain or ""))
        )
        return (hits[-1].value or "").split("_")[0]

    def request(
        self,
        api: str,
        data: dict[str, Any],
        version: str = "1.0",
        max_token_retries: int = 2,
    ) -> dict[str, Any]:
        """Send one mtop request and return the response `data` object.

        Hardening (P1-3): only APIs in ALLOWED_APIS (read-only search) may be
        called; anything else raises PermissionError before any I/O.
        P2: `version` must match ^[0-9.]+$ — it is interpolated into the URL
        path, so dots-only is validated before any request is built.
        """
        if api not in ALLOWED_APIS:
            raise PermissionError(
                f"接口 {api!r} 不在只读白名单内（允许：{sorted(ALLOWED_APIS)}）"
            )
        if not _VERSION_RE.fullmatch(version):
            raise XianyuError(f"非法接口版本号：{version!r}（仅允许数字与点）")
        data_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        last_ret = ""
        for _ in range(max_token_retries + 1):
            t = str(int(time.time() * 1000))
            params = {
                "jsv": "2.7.2",
                "appKey": APP_KEY,
                "t": t,
                "sign": mtop_sign(self._token(), t, APP_KEY, data_str),
                "v": version,
                "type": "originaljson",
                "accountSite": "xianyu",
                "dataType": "json",
                "timeout": "20000",
                "api": api,
                "sessionOption": "AutoLoginOnly",
            }
            resp = self._client.post(
                f"/h5/{api}/{version}/", params=params, data={"data": data_str}
            )
            if 300 <= resp.status_code < 400:
                # Legitimate mtop search responses are always 200 JSON.  A
                # redirect (with redirects disabled) is abnormal/risk-control
                # behaviour: stop and let the upper layer treat it as punished.
                # The attacker-controlled Location header is logged only as
                # printable text truncated to 120 chars (P2): no ANSI/CR/LF
                # escape into terminals, no megabyte echo.
                loc = resp.headers.get("location", "?")
                loc = "".join(ch for ch in loc if ch.isprintable())
                if len(loc) > 120:
                    loc = loc[:120] + "…"
                raise RateLimitedError(
                    f"接口返回重定向（HTTP {resp.status_code} → {loc}），按风控中断"
                )
            try:
                body = resp.json()
            except Exception:
                text = resp.text[:300]
                if "punish" in text or "x5sec" in text or resp.status_code in (419, 429):
                    raise RateLimitedError("触发风控：返回了非 JSON 的拦截页") from None
                raise ParseError(
                    f"响应不是 JSON（HTTP {resp.status_code}）：{text}"
                ) from None

            ret_list = body.get("ret") or ["FAIL_SYS_UNKNOWN::空响应"]
            ret = ret_list[0] if isinstance(ret_list, list) else str(ret_list)
            last_ret = ret
            if str(ret).startswith("SUCCESS"):
                return body.get("data") or {}
            if "TOKEN" in str(ret):
                # The refreshed token already landed in the cookie jar via
                # Set-Cookie; retry immediately.
                time.sleep(0.5)
                continue
            if any(k in str(ret) for k in ("SESSION_EXPIRED", "ILLEGAL_ACCESS", "AUTH")):
                raise SessionExpiredError(f"登录已失效（{ret}）")
            if any(k in str(ret) for k in ("RGV587", "USER_VALIDATE")) or "punish" in json.dumps(
                body
            ):
                raise RateLimitedError(f"触发风控（{ret}）")
            raise XianyuError(f"接口返回失败：{ret}")
        raise TokenError(f"token 刷新重试耗尽（{last_ret}）")
