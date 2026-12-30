"""只读行情数据源。

仅使用公开 HTTP 接口；网络失败或数据缺失时返回 error 字段，不伪造行情。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (compatible; AcmeFundWatch/0.1.0)"
SINA_HEADERS = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"}
FUND_HEADERS = {"User-Agent": UA, "Referer": "https://fundf10.eastmoney.com/"}
SUGGEST_HEADERS = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
SUGGEST_URL = (
    "https://searchapi.eastmoney.com/api/suggest/get"
    "?input={keyword}&type=14"
    "&token=D43BF722C8E33BDC906FB84D85E326E8&count=30"
)
SINA_LIST_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData?page={page}&num=100&sort=amount&asc=0&node=hs_a"
)
SINA_LIST_HEADERS = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"}
FUND_LIST_URL = "https://fund.eastmoney.com/js/fundcode_search.js"
FUND_LIST_HEADERS = {"User-Agent": UA, "Referer": "https://fund.eastmoney.com/"}
_INDEX_CODES = [
    ("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指"),
    ("sh000300", "沪深300"), ("sz399300", "沪深300"), ("sh000905", "中证500"),
    ("sh000852", "中证1000"), ("sh000016", "上证50"), ("sh000688", "科创50"),
    ("sh000698", "科创100"), ("sz399330", "深证100"), ("sh000906", "中证800"),
    ("sh000985", "中证全指"), ("sz399005", "中小板指"), ("sz399673", "创业板50"),
    ("sh000903", "中证100"), ("sh000010", "上证180"), ("sh000009", "上证380"),
    ("sh000922", "中证红利"), ("sh000015", "红利指数"), ("sh000819", "有色金属"),
    ("sh000827", "中证环保"), ("sh000928", "中证能源"), ("sh000986", "全指能源"),
    ("sh000987", "全指材料"), ("sh000988", "全指工业"), ("sh000989", "全指可选"),
    ("sh000990", "全指消费"), ("sh000991", "全指医药"), ("sh000993", "全指信息"),
    ("sz399395", "国证有色"), ("sz399396", "国证食品"), ("sz399975", "证券公司"),
    ("sz399986", "中证银行"), ("sz399989", "中证医疗"), ("sz399997", "中证白酒"),
    ("sz399303", "国证2000"),
]
_CLASSIFY_GROUP = {
    "AStock": "A Stock",
    "Index": "Index",
    "OTCFUND": "Fund",
    "Fund": "Fund",
}
TIMEOUT = 6
SINA_LINE = re.compile(r'var hq_str_([a-z]{2}\d{6})="([^"]*)"')
SINA_SYMBOL = re.compile(r"^(sh|sz)\d{6}$", re.IGNORECASE)
FUND_CODE = re.compile(r"^(?:fund:)?(\d{6})$", re.IGNORECASE)


def is_trading_hours() -> bool:
    """A 股交易时段（北京时间，周一至周五 09:30-11:30、13:00-15:00）。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= minutes < 11 * 60 + 30) or (
        13 * 60 <= minutes < 15 * 60
    )


def _opener(relay_url: str) -> urllib.request.OpenerDirector:
    relay = (relay_url or "").strip()
    if relay:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": relay, "https": relay})
        )
    return urllib.request.build_opener()


def _get(url: str, headers: dict[str, str], relay_url: str,
         retries: int = 2) -> str:
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with _opener(relay_url).open(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("gbk", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.25 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _quote(code: str, name: str, price: str, change_pct: float | None,
           note: str, currency: str = "¥", error: str = "") -> dict:
    return {
        "code": code,
        "name": name,
        "price": price,
        "change_pct": change_pct,
        "note": note,
        "currency": currency,
        "error": error,
    }


def _sina_quotes(symbols: list[str], relay_url: str) -> dict[str, dict]:
    if not symbols:
        return {}
    normalized = [s.lower() for s in symbols]
    url = "https://hq.sinajs.cn/list=" + ",".join(normalized)
    text = _get(url, SINA_HEADERS, relay_url)
    result: dict[str, dict] = {}
    for match in SINA_LINE.finditer(text):
        symbol, payload = match.group(1), match.group(2)
        fields = payload.split(",")
        if len(fields) < 4 or not fields[3]:
            result[symbol] = _quote(symbol, fields[0] if fields else symbol, "",
                                    None, "无行情", error="接口返回空数据")
            continue
        name = fields[0]
        price = fields[3]
        try:
            prev_close = float(fields[2])
            pct = (float(price) - prev_close) / prev_close * 100 if prev_close else None
        except ValueError:
            pct = None
        stamp = f"{fields[30]} {fields[31]}" if len(fields) > 31 else "实时"
        is_index = symbol.startswith(("sh000", "sz399"))
        result[symbol] = _quote(symbol, name, price, pct, stamp,
                                currency="" if is_index else "¥")
    return result


_FUND_NAMES: dict[str, str] = {}
_FUND_NAME_RE = re.compile(r'var fS_name\s*=\s*"([^"]+)"')


def _fund_name(code: str, relay_url: str) -> str:
    if code in _FUND_NAMES:
        return _FUND_NAMES[code]
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    try:
        match = _FUND_NAME_RE.search(_get(url, FUND_HEADERS, relay_url))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return code
    name = match.group(1) if match else code
    if name:
        _FUND_NAMES[code] = name
    return name


def _fund_quote(code: str, relay_url: str) -> dict:
    url = (
        "https://api.fund.eastmoney.com/f10/lsjz"
        f"?fundCode={code}&pageIndex=1&pageSize=1"
    )
    data = json.loads(_get(url, FUND_HEADERS, relay_url))
    rows = (data.get("Data") or {}).get("LSJZList") or []
    if not rows:
        return _quote("fund:" + code, _fund_name(code, relay_url), "",
                      None, "无净值", error="暂无净值数据")
    row = rows[0]
    try:
        pct = float(row["JZZZL"]) if row.get("JZZZL") not in (None, "") else None
    except ValueError:
        pct = None
    return _quote(
        "fund:" + code,
        _fund_name(code, relay_url),
        row.get("DWJZ", ""),
        pct,
        "净值 " + str(row.get("FSRQ", "")),
    )


def _to_watchlist_code(row: dict) -> str | None:
    """把东方财富建议条目转成插件自选代码；不支持的市场返回 None。"""
    classify = str(row.get("Classify") or "")
    code = str(row.get("Code") or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    if classify in ("AStock", "Index"):
        mkt = str(row.get("MktNum") or "")
        if mkt not in ("0", "1"):
            return None
        return ("sh" if mkt == "1" else "sz") + code
    if classify in ("OTCFUND", "Fund"):
        return "fund:" + code
    return None


def search_symbols(keyword: str, relay_url: str = "",
                   group: str | None = None) -> list[dict]:
    """按名称、代码或拼音搜索可加入自选的标的。

    返回 [{code, name, group, label, detail}]，仅含受支持的 A 股 / 指数 / 基金。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    url = SUGGEST_URL.format(keyword=urllib.parse.quote(keyword))
    data = json.loads(_get(url, SUGGEST_HEADERS, relay_url))
    rows = (data.get("QuotationCodeTable") or {}).get("Data") or []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        classify = str(row.get("Classify") or "")
        target_group = _CLASSIFY_GROUP.get(classify)
        if not target_group or (group and target_group != group):
            continue
        code = _to_watchlist_code(row)
        if not code or code in seen:
            continue
        seen.add(code)
        name = str(row.get("Name") or code)
        out.append({
            "code": code,
            "name": name,
            "group": target_group,
            "label": f"{name} ({code})",
            "detail": f"{target_group} · {row.get('SecurityTypeName') or classify}",
        })
    return out[:30]


def _catalog_item(code: str, name: str, group: str, detail: str) -> dict:
    return {
        "code": code,
        "name": name,
        "group": group,
        "label": f"{name} ({code})",
        "detail": detail[:200],
    }


def _stock_catalog(limit: int, relay_url: str) -> list[dict]:
    out: list[dict] = []
    for page in range(1, (limit // 100) + 2):
        url = SINA_LIST_URL.format(page=page)
        try:
            rows = json.loads(_get(url, SINA_LIST_HEADERS, relay_url, retries=3))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            break
        if not isinstance(rows, list) or not rows:
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "").lower()
            if not SINA_SYMBOL.match(symbol):
                continue
            code6 = symbol[2:]
            out.append(_catalog_item(symbol, str(row.get("name") or symbol),
                                     "A Stock", f"A Stock · {code6}"))
            if len(out) >= limit:
                return out
    return out


def _index_catalog() -> list[dict]:
    return [_catalog_item(code, name, "Index", f"指数 · {code[2:]}")
            for code, name in _INDEX_CODES]


def _fund_catalog(limit: int, relay_url: str) -> list[dict]:
    text = _get(FUND_LIST_URL, FUND_LIST_HEADERS, relay_url, retries=3).lstrip("\ufeff")
    match = re.search(r"var r\s*=\s*(\[.*\]);?\s*$", text.strip(), re.S)
    if not match:
        return []
    out: list[dict] = []
    for row in json.loads(match.group(1)):
        if not isinstance(row, list) or len(row) < 4:
            continue
        code, abbr, name, ftype = [str(x or "") for x in row[:4]]
        if not re.fullmatch(r"\d{6}", code) or "(后端)" in name:
            continue
        out.append(_catalog_item("fund:" + code, name, "Fund",
                                 f"{ftype or '基金'} · {abbr}"))
        if len(out) >= limit:
            return out
    return out


def load_catalog(relay_url: str = "",
                 limits: dict[str, int] | None = None) -> dict[str, list[dict]]:
    """预加载 A 股 / 指数 / 基金候选目录，供 Winc 快速选择列表直接过滤。"""
    limits = limits or {"A Stock": 900, "Index": 466, "Fund": 900}
    result: dict[str, list[dict]] = {}
    for group in ("A Stock", "Index", "Fund"):
        for _ in range(2):
            try:
                if group == "Fund":
                    result[group] = _fund_catalog(limits["Fund"], relay_url)
                elif group == "Index":
                    result[group] = _index_catalog()
                else:
                    result[group] = _stock_catalog(limits[group], relay_url)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError):
                result[group] = []
            if result[group]:
                break
    return result


def fetch_quotes(watchlist: str, relay_url: str = "") -> list[dict]:
    """按自选列表顺序返回行情；每条失败项带 error，不填充虚构数值。"""
    codes = [c.strip() for c in (watchlist or "").split(",") if c.strip()]
    sina_symbols: list[str] = []
    for code in codes:
        if SINA_SYMBOL.match(code):
            sina_symbols.append(code.lower())
    sina_map: dict[str, dict] = {}
    sina_error = ""
    if sina_symbols:
        try:
            sina_map = _sina_quotes(sina_symbols, relay_url)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            sina_error = f"行情请求失败: {exc}"

    quotes: list[dict] = []
    for code in codes:
        low = code.lower()
        if SINA_SYMBOL.match(code):
            item = sina_map.get(low)
            if item is None:
                item = _quote(code, code, "", None, "失败", error=sina_error or "未返回该代码")
            quotes.append(item)
        elif FUND_CODE.match(code):
            fund_code = FUND_CODE.match(code).group(1)
            try:
                quotes.append(_fund_quote(fund_code, relay_url))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
                quotes.append(_quote("fund:" + fund_code, fund_code, "", None,
                                     "失败", error=f"净值请求失败: {exc}"))
        else:
            quotes.append(_quote(code, code, "", None, "不支持",
                                 error="格式应为 sh600519 / sz000001 / fund:000001"))
    return quotes
