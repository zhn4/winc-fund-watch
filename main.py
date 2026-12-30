"""winc-fund-watch 主进程：Winc JSON-RPC 2.0 over stdin/stdout。

消息以 Content-Length 头分帧，格式与 LSP 相同。为让 Winc 始终保持消息有序：

- 所有 stdout 写入只在主线程进行，一帧一次 write + flush；
- stdin 通过 os.read(0, ...) 直接解析帧，不占用 sys.stdin.buffer 的锁，
  避免后台读取线程在进程退出时触发 Python 的 _enter_buffered_busy 崩溃；
- 网络抓取在独立 worker 中执行，主线程短超时轮询，绝不因 IO 阻塞；
- 刷新请求按 generation 合并，丢弃过期结果，避免消息洪泛。
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import sys
import threading
import time
import unicodedata

import provider

OUT = sys.stdout.buffer
PAGE = "center"
STATUS_ID = "fund-watch"

SETTINGS: dict = {
    "watchlist": "sh000001,sh600519,fund:000001",
    "refreshSeconds": 5,
    "relayUrl": "",
    "showStatus": True,
    "riseColor": "#d93025",
    "fallColor": "#1a9d5a",
}

STOP = threading.Event()
INBOX: queue.Queue = queue.Queue()
JOBS: queue.Queue = queue.Queue()
RESULTS: queue.Queue = queue.Queue()
CATALOG_JOBS: queue.Queue = queue.Queue()

OPEN_PAGES: set[str] = set()
QUOTES: list[dict] = []
LAST_STATUS: str | None = None
GENERATION = 0
INFLIGHT = False
NOTICE = ""

# 通过「搜索添加」加入的标的额外持久化在插件本地，不改动 Winc 设置里的默认自选。
_APPDATA = os.environ.get("APPDATA")
_CONFIG_DIR = (os.path.join(_APPDATA, "winc", "plugins", "winc-fund-watch")
               if _APPDATA else
               os.path.join(os.path.expanduser("~"), ".config", "winc",
                            "plugins", "winc-fund-watch"))
WATCHLIST_FILE = os.path.join(_CONFIG_DIR, "watchlist.json")
CATALOG_FILE = os.path.join(_CONFIG_DIR, "catalog.json")
LEGACY_CONFIG_DIR = os.path.join(os.path.dirname(_CONFIG_DIR), "acme.fund-watch")


def _migrate_legacy_config() -> None:
    """插件 id 由 acme.fund-watch 改为 winc-fund-watch 后，一次性迁移旧自选与目录缓存。"""
    try:
        if (os.path.abspath(LEGACY_CONFIG_DIR) == os.path.abspath(_CONFIG_DIR)
                or not os.path.isdir(LEGACY_CONFIG_DIR)):
            return
        for name in ("watchlist.json", "catalog.json"):
            src = os.path.join(LEGACY_CONFIG_DIR, name)
            dst = os.path.join(_CONFIG_DIR, name)
            if os.path.isfile(src) and not os.path.exists(dst):
                os.makedirs(_CONFIG_DIR, exist_ok=True)
                with open(src, "rb") as f_in, open(dst, "wb") as f_out:
                    f_out.write(f_in.read())
    except OSError as exc:
        print(f"winc-fund-watch: cannot migrate legacy config: {exc}", file=sys.stderr)
EXTRA_CODES: list[str] = []
ORDER: list[str] = []  # 自选显示顺序（含设置里的默认标的），持久化在 watchlist.json
REMOVED: set[str] = set()  # 用户已删除的代码（含设置里的默认标的），避免重启后复现
CATALOG: dict[str, list[dict]] = {"Index": [], "A Stock": [], "Fund": []}
VALID_CODE = re.compile(r"^(?:(?:sh|sz)\d{6}|fund:\d{6})$", re.IGNORECASE)

NEXT_ID = 1
PENDING: dict[int, dict] = {}
SEARCH_ACTIVE = False
IMPORT_ACTIVE = False


def send(message: dict) -> None:
    """仅由主线程调用：写入一帧 JSON-RPC 消息。"""
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    frame = b"Content-Length: %d\r\n\r\n" % len(body) + body
    OUT.write(frame)
    OUT.flush()


def notify(method: str, params: dict) -> None:
    send({"jsonrpc": "2.0", "method": method, "params": params})


def request(method: str, params: dict, context: dict) -> int:
    """仅由主线程调用：发送带 id 的 JSON-RPC 请求并记录回调上下文。"""
    global NEXT_ID
    req_id = NEXT_ID
    NEXT_ID += 1
    PENDING[req_id] = context
    send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    return req_id


def _valid_codes(values) -> list[str]:
    if not isinstance(values, list):
        return []
    return [str(c).strip().lower() for c in values
            if isinstance(c, str) and VALID_CODE.match(str(c).strip())]


def load_extra_codes() -> list[str]:
    global ORDER, REMOVED
    _migrate_legacy_config()
    try:
        with open(WATCHLIST_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            ORDER = []
            REMOVED = set()
            return []
        ORDER = _valid_codes(data.get("order"))
        REMOVED = set(_valid_codes(data.get("removed")))
        return _valid_codes(data.get("watchlist"))
    except (OSError, ValueError):
        ORDER = []
        REMOVED = set()
        return []


def save_extra_codes() -> None:
    try:
        os.makedirs(_CONFIG_DIR, exist_ok=True)
        tmp = WATCHLIST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"watchlist": EXTRA_CODES, "order": ORDER,
                       "removed": sorted(REMOVED)}, f,
                      ensure_ascii=False, indent=2)
        os.replace(tmp, WATCHLIST_FILE)
    except OSError as exc:
        print(f"winc-fund-watch: cannot save watchlist: {exc}", file=sys.stderr)


def current_watchlist() -> str:
    """合并设置与本地自选，排除已删除项并按 ORDER 输出；同时同步内存顺序。"""
    global ORDER
    # 多行设置框里每行一个，或沿用旧格式用逗号/空格/分号分隔。
    base = [c.strip()
            for c in re.split(r"[,，;；\s]+", str(SETTINGS.get("watchlist") or ""))
            if c.strip()]
    valid: list[str] = []
    seen: set[str] = set()
    for code in base + EXTRA_CODES:
        key = code.lower()
        if key in REMOVED or key in seen:
            continue
        seen.add(key)
        valid.append(key)
    valid_set = set(valid)
    ordered = [c for c in ORDER if c in valid_set]
    placed = set(ordered)
    ordered.extend(c for c in valid if c not in placed)
    ORDER = ordered
    return ",".join(ordered)


def _id_code(code: str) -> str:
    """代码转为节点 id 友好形式（fund:000001 -> fund_000001）。"""
    return code.replace(":", "_")


def _code_from_id(raw: str) -> str:
    return ("fund:" + raw[5:]) if raw.startswith("fund_") else raw


def load_catalog_file() -> None:
    try:
        with open(CATALOG_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        for group in CATALOG:
            items = data.get(group)
            if isinstance(items, list) and items:
                CATALOG[group] = [x for x in items
                                  if isinstance(x, dict) and x.get("code")
                                  and x.get("label")]
    except (OSError, ValueError):
        pass


def save_catalog_file() -> None:
    try:
        os.makedirs(_CONFIG_DIR, exist_ok=True)
        tmp = CATALOG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(CATALOG, f, ensure_ascii=False)
        os.replace(tmp, CATALOG_FILE)
    except OSError as exc:
        print(f"winc-fund-watch: cannot save catalog: {exc}", file=sys.stderr)


class FrameReader:
    """从 fd 0 直接解析 Content-Length 帧，不触碰 sys.stdin 的缓冲锁。"""

    def __init__(self, fd: int = 0) -> None:
        self.fd = fd
        self.buf = bytearray()

    def _read_line(self) -> bytes | None:
        while True:
            idx = self.buf.find(b"\n")
            if idx >= 0:
                line = bytes(self.buf[:idx])
                del self.buf[:idx + 1]
                return line.rstrip(b"\r")
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                return None
            if not chunk:
                return None
            self.buf.extend(chunk)

    def read(self) -> dict | None:
        length = 0
        while True:
            line = self._read_line()
            if line is None:
                return None
            if not line:
                break
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        if not length:
            return None
        while len(self.buf) < length:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                return None
            if not chunk:
                return None
            self.buf.extend(chunk)
        body = bytes(self.buf[:length])
        del self.buf[:length]
        return json.loads(body.decode("utf-8"))


def stdin_reader() -> None:
    try:
        frames = FrameReader()
        while not STOP.is_set():
            message = frames.read()
            if message is None:
                break
            INBOX.put(message)
    except Exception:
        pass
    finally:
        INBOX.put(None)


def _drain(q: queue.Queue) -> None:
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            return


def fetch_worker() -> None:
    """后台抓取行情，不参与任何 stdout 写入。"""
    while not STOP.is_set():
        try:
            job = JOBS.get(timeout=0.2)
        except queue.Empty:
            continue
        if job is None:
            break
        generation, watchlist, relay = job
        try:
            quotes = provider.fetch_quotes(watchlist, relay)
        except Exception as exc:  # 兜底：网络异常时展示错误，不伪造数据
            quotes = [
                provider._quote(c, c, "", None, "失败", error=f"请求失败: {exc}")
                for c in watchlist.split(",") if c.strip()
            ]
        RESULTS.put((generation, quotes))


def catalog_worker() -> None:
    """后台预加载候选目录并缓存，不参与任何 stdout 写入。"""
    while not STOP.is_set():
        try:
            relay = CATALOG_JOBS.get(timeout=0.2)
        except queue.Empty:
            continue
        if relay is None:
            break
        time.sleep(1.0)  # 避开首屏行情并发，减少接口主动断连
        try:
            loaded = provider.load_catalog(relay)
            if any(loaded.values()):
                CATALOG.update(loaded)
                save_catalog_file()
        except Exception as exc:
            print(f"winc-fund-watch: catalog load failed: {exc}", file=sys.stderr)


def _interval() -> int:
    try:
        return max(3, int(SETTINGS.get("refreshSeconds", 5)))
    except (TypeError, ValueError):
        return 5


def _apply_settings(raw: dict | None) -> None:
    if not isinstance(raw, dict):
        return
    for key in SETTINGS:
        if key in raw and raw[key] is not None:
            SETTINGS[key] = raw[key]
    try:
        SETTINGS["refreshSeconds"] = max(3, int(SETTINGS["refreshSeconds"]))
    except (TypeError, ValueError):
        SETTINGS["refreshSeconds"] = 5


def _show_status() -> bool:
    value = SETTINGS.get("showStatus")
    return value is True or value == "true"


def _pct_text(pct: float | None) -> str:
    if pct is None:
        return "—"
    return f"{pct:+.2f}%"


_ARROW_WIDTH = 4          # 双箭头最大显示宽度，用于补偿单箭头行以保持后续列对齐
_ARROW_GAP = " "          # 箭头与涨跌幅间距（约 8~10px）
_PCT_WIDTH = 7
_PRICE_WIDTH = 10
_GROUP_ORDER = ("Index", "A Stock", "Fund", "Other")


def _char_width(ch: str) -> int:
    """按等宽字体估算字符宽度：全角/宽字符及几何箭头占 2 列。"""
    if ch in ("▲", "▼", "↑", "↓"):
        return 2
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _pad(text: str, width: int) -> str:
    used = _disp_width(text)
    if used <= width:
        return text + " " * (width - used)
    out, current = "", 0
    for ch in text:
        step = _char_width(ch)
        if current + step > width - 1:
            break
        out += ch
        current += step
    return out + "…"


def _cell(text: str, color: str | None = None, bold: bool = False):
    span: dict = {"text": text}
    if color:
        span["fg"] = color
    if bold:
        span["bold"] = True
    return span


def _group_of(code: str) -> str:
    code = code.lower()
    if code.startswith("fund:"):
        return "Fund"
    if code.startswith(("sh000", "sz399")):
        return "Index"
    if code.startswith(("sh", "sz")):
        return "A Stock"
    return "Other"


def _arrow(pct: float | None) -> str:
    """标准涨跌箭头 ▲/▼；上涨达到 2% 叠加为两个，下跌固定单个 ▼。"""
    if pct is None or pct == 0:
        return ""
    if pct > 0:
        return "▲▲" if pct >= 2.0 else "▲"
    return "▼"


def _build_nodes() -> list[dict]:
    quotes = list(QUOTES)
    rise = str(SETTINGS.get("riseColor") or "#d93025")
    fall = str(SETTINGS.get("fallColor") or "#1a9d5a")

    # 仿照截图：按市场分组，每行「涨跌箭头 + 涨跌幅 + 左对齐价格 + [名称]」，
    # 箭头与涨跌幅相隔约 10px。
    # 原生 table 单元格不支持 fg，因此用等宽 text 的 spans 实现精确对齐与着色。
    groups: dict[str, list[dict]] = {name: [] for name in _GROUP_ORDER}
    for item in quotes:
        groups[_group_of(item["code"])].append(item)

    nodes: list[dict] = [{"type": "heading", "text": "自选行情"}]
    errors: list[str] = []
    for group_name in _GROUP_ORDER:
        items = groups[group_name]
        if not items and group_name == "Other":
            continue
        children: list[dict] = [
            {"type": "text", "spans": [
                _cell(f"▾ {group_name} ({len(items)})  ", bold=True),
            ]},
        ]
        if group_name != "Other":
            children.append({"type": "button",
                             "id": "add:" + group_name.replace(" ", ""),
                             "text": "+ 添加", "compact": True})
        nodes.append({"type": "box", "direction": "row", "children": children})
        for index, item in enumerate(items):
            pct = item["change_pct"]
            color = None if pct is None or pct == 0 else (rise if pct > 0 else fall)
            price = item["price"]
            if price and item["currency"]:
                price = item["currency"] + price
            if item["error"]:
                price = "—"
                errors.append(f'{item["code"]} {item["name"] or ""}: {item["error"]}')
            arrow = _arrow(pct)
            # 箭头与涨跌幅固定间隔 1 空格（约 10px），再按箭头实际宽度补偿空格，
            # 使价格列与名称列仍然整齐对齐。
            pct_gap = " " * (2 + max(0, _ARROW_WIDTH - _disp_width(arrow)))
            spans = [
                _cell(arrow, color),
                _ARROW_GAP,
                _cell(_pad(_pct_text(pct), _PCT_WIDTH), color),
                pct_gap,
                _cell(_pad(price, _PRICE_WIDTH), color),
                "  ",
                _cell(f'[{item["name"] or item["code"]}]'),
            ]
            # 每行末尾提供组内上移 / 下移入口，只在可移动方向显示。
            # 用 link 而非 button：同为 winc/click 目标，但只有字符大小、无按钮边框与内边距。
            code_id = _id_code(item["code"])
            children: list[dict] = [{"type": "text", "mono": True, "spans": spans}]
            if index > 0:
                children.append({"type": "link", "id": "move:up:" + code_id,
                                 "text": "↑"})
            if index < len(items) - 1:
                children.append({"type": "link", "id": "move:down:" + code_id,
                                 "text": "↓"})
            children.append({"type": "link", "id": "del:" + code_id,
                             "text": "×"})
            nodes.append({"type": "box", "direction": "row",
                          "id": "row:" + code_id, "gap": 4, "children": children})
        nodes.append({"type": "separator"})

    if errors:
        nodes.append({"type": "text", "text": " · ".join(errors), "muted": True})
    if NOTICE:
        nodes.append({"type": "text", "text": NOTICE, "muted": True})
    nodes.extend([
        {"type": "text", "text": "涨红跌绿 · 基金为最近披露净值 · 公开数据仅供参考，不构成投资建议",
         "muted": True},
        {"type": "box", "direction": "row", "children": [
            {"type": "button", "id": "search", "text": "搜索添加", "compact": True},
            {"type": "button", "id": "import", "text": "导入 LeekFund", "compact": True},
            {"type": "button", "id": "refresh", "text": "刷新", "compact": True},
        ]},
    ])
    return nodes


def render_all() -> None:
    """不带 tab 广播到页面所有标签，与官方模板一致。"""
    nodes = _build_nodes()
    for page in sorted(OPEN_PAGES):
        notify("winc/render", {"page": page, "width": "wide", "nodes": nodes})


def update_status() -> None:
    global LAST_STATUS
    if not _show_status():
        text = None
    else:
        parts = [
            f'{item["name"]} {_pct_text(item["change_pct"])}'
            for item in QUOTES if item["change_pct"] is not None
        ][:2]
        text = " · ".join(parts)[:48] if parts else "行情暂不可用"
    if text == LAST_STATUS:
        return
    LAST_STATUS = text
    params: dict = {"id": STATUS_ID, "text": text}
    if text is not None:
        params["tooltip"] = "winc-fund-watch · 公开行情，仅供参考"
        params["align"] = "right"
    notify("winc/setStatus", params)


def request_refresh(force: bool = False) -> None:
    """合并刷新请求：已有抓取在途时不重复提交，避免消息洪泛和任务饿死。"""
    global GENERATION, INFLIGHT
    if INFLIGHT and not force:
        return
    if force:
        _drain(JOBS)
    GENERATION += 1
    _drain(RESULTS)
    if not OPEN_PAGES:
        return
    JOBS.put((GENERATION, current_watchlist(),
              str(SETTINGS.get("relayUrl") or "")))
    INFLIGHT = True


_GROUP_BY_ID = {
    "add:Index": "Index",
    "add:AStock": "A Stock",
    "add:Fund": "Fund",
    "add:Other": "Other",
}

_FALLBACK: dict[str, list[tuple[str, str, str]]] = {
    "Index": [
        ("sh000001", "上证指数", "指数 · 000001"),
        ("sz399001", "深证成指", "指数 · 399001"),
        ("sz399006", "创业板指", "指数 · 399006"),
        ("sh000300", "沪深300", "指数 · 000300"),
        ("sz399300", "沪深300", "指数 · 399300"),
        ("sh000905", "中证500", "指数 · 000905"),
        ("sh000852", "中证1000", "指数 · 000852"),
        ("sh000688", "科创50", "指数 · 000688"),
    ],
    "A Stock": [
        ("sh600519", "贵州茅台", "A Stock · 600519"),
        ("sz000001", "平安银行", "A Stock · 000001"),
        ("sz300750", "宁德时代", "A Stock · 300750"),
        ("sh601318", "中国平安", "A Stock · 601318"),
        ("sz000858", "五粮液", "A Stock · 000858"),
        ("sh600036", "招商银行", "A Stock · 600036"),
        ("sh601899", "紫金矿业", "A Stock · 601899"),
        ("sz002594", "比亚迪", "A Stock · 002594"),
    ],
    "Fund": [
        ("fund:000001", "华夏成长混合", "混合型-灵活 · HXCZHH"),
        ("fund:510300", "沪深300ETF华泰柏瑞", "基金 · 510300"),
        ("fund:161725", "招商中证白酒指数", "基金 · 161725"),
        ("fund:110022", "易方达消费行业股票", "基金 · 110022"),
    ],
}


def _fallback_items(group: str) -> list[dict]:
    return [{"code": c, "name": n, "group": group,
             "label": f"{n} ({c})", "detail": d}
            for c, n, d in _FALLBACK.get(group, [])]


def _pick_items(group: str | None) -> list[dict]:
    if group:
        return (CATALOG.get(group) or _fallback_items(group))[:1000]
    quotas = {"Index": 200, "A Stock": 400, "Fund": 400}
    out: list[dict] = []
    for name, quota in quotas.items():
        out.extend((CATALOG.get(name) or _fallback_items(name))[:quota])
    return out[:1000]


def start_pick(group: str | None) -> None:
    """点击分类「+ 添加」或「搜索添加」后，直接弹出可过滤的快速选择列表。"""
    global SEARCH_ACTIVE, NOTICE
    if SEARCH_ACTIVE:
        return
    items = _pick_items(group)
    if not items:
        NOTICE = "候选目录尚未就绪，请稍后重试"
        render_all()
        return
    SEARCH_ACTIVE = True
    NOTICE = ""
    render_all()
    request("winc/showPick", {
        "title": "选择要添加的标的（可直接输入名称 / 代码 / 拼音过滤）",
        "items": [{"label": x["label"], "detail": x["detail"]}
                  for x in items],
        "selected": 0,
    }, {"stage": "pick", "items": items})


def add_codes(codes: list[str]) -> int:
    """把新标的写入本地自选文件并刷新行情，返回实际新增数量。"""
    added = 0
    current_watchlist()  # 同步 ORDER
    existing = {c for c in ORDER}
    for code in codes:
        key = code.lower()
        if key in existing or not VALID_CODE.match(key):
            continue
        REMOVED.discard(key)  # 重新添加已删除的标的
        EXTRA_CODES.append(key)
        ORDER.append(key)
        existing.add(key)
        added += 1
    if added:
        save_extra_codes()
        request_refresh(force=True)
    return added


def move_code(code: str, delta: int) -> bool:
    """在同一市场分组内上移（delta=-1）或下移（delta=+1），并持久化顺序。"""
    current_watchlist()  # 同步 ORDER
    key = code.lower()
    group = _group_of(key)
    idxs = [i for i, c in enumerate(ORDER) if _group_of(c) == group]
    group_codes = [ORDER[i] for i in idxs]
    if key not in group_codes:
        return False
    pos = group_codes.index(key)
    target = pos + delta
    if target < 0 or target >= len(group_codes):
        return False
    group_codes[pos], group_codes[target] = group_codes[target], group_codes[pos]
    for i, c in zip(idxs, group_codes):
        ORDER[i] = c
    save_extra_codes()

    # 即时调整已展示的行情顺序，无需等待网络刷新
    qidxs = [i for i, q in enumerate(QUOTES) if _group_of(q["code"]) == group]
    qcodes = [QUOTES[i]["code"].lower() for i in qidxs]
    if key in qcodes:
        qpos = qcodes.index(key)
        qtarget = qpos + delta
        if 0 <= qtarget < len(qidxs):
            QUOTES[qidxs[qpos]], QUOTES[qidxs[qtarget]] = \
                QUOTES[qidxs[qtarget]], QUOTES[qidxs[qpos]]
    render_all()
    request_refresh(force=True)
    return True


def remove_code(code: str) -> bool:
    """从自选中移除标的（含设置里的默认标的），并持久化，重启后不复现。"""
    global NOTICE
    key = code.lower()
    if not VALID_CODE.match(key) or key not in current_watchlist().split(","):
        return False
    old = next((q for q in QUOTES if q["code"].lower() == key), None)
    label = (old or {}).get("name") or key
    REMOVED.add(key)
    if key in EXTRA_CODES:
        EXTRA_CODES.remove(key)
    ORDER[:] = [c for c in ORDER if c != key]
    save_extra_codes()
    QUOTES[:] = [q for q in QUOTES if q["code"].lower() != key]
    NOTICE = f"已移除 {label} ({key})，可通过「搜索添加」重新加入"
    render_all()
    request_refresh(force=True)
    return True


def parse_leekfund(text: str) -> list[str]:
    """从 leek-fund.settings.json 提取指数 / A股 / 基金代码，按源顺序去重。

    只保留本插件支持的 3 大分类（Index / A Stock / Fund），
    港股、美股、期货、虚拟货币等代码自动忽略。
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(code) -> None:
        key = str(code or "").strip().lower()
        if not VALID_CODE.match(key) or key in seen:
            return
        seen.add(key)
        out.append(key)

    # 股票与指数：优先按 stockPortfolio 的 sort 顺序，其次兼容旧的 stocks 数组
    portfolio = data.get("leek-fund.stockPortfolio")
    if isinstance(portfolio, dict) and isinstance(portfolio.get("groups"), list):
        groups = sorted(
            (g for g in portfolio["groups"] if isinstance(g, dict)),
            key=lambda g: g.get("sort", 0) if isinstance(g.get("sort", 0), (int, float)) else 0,
        )
        for group in groups:
            raw_items = group.get("items")
            if not isinstance(raw_items, list):
                continue
            items = sorted(
                (it for it in raw_items if isinstance(it, dict)),
                key=lambda it: it.get("sort", 0) if isinstance(it.get("sort", 0), (int, float)) else 0,
            )
            for item in items:
                _add(item.get("code"))
    stocks = data.get("leek-fund.stocks")
    if isinstance(stocks, list):
        for code in stocks:
            if isinstance(code, str):
                _add(code)

    # 基金：leek-fund.funds 支持分组二维数组或扁平数组
    funds = data.get("leek-fund.funds")
    if isinstance(funds, list):
        flat: list[str] = []
        for item in funds:
            if isinstance(item, str):
                flat.append(item)
            elif isinstance(item, list):
                flat.extend(str(x) for x in item
                            if isinstance(x, (str, int)) and not isinstance(x, bool))
        for code in flat:
            s = code.strip()
            if re.fullmatch(r"\d{6}", s):
                _add("fund:" + s)

    return [c for c in out if _group_of(c) in ("Index", "A Stock", "Fund")]


def start_import() -> None:
    """选择 leek-fund.settings.json 并导入 3 大分类（由 Winc 授权读取，无需 file 权限）。"""
    global IMPORT_ACTIVE, NOTICE
    if IMPORT_ACTIVE or SEARCH_ACTIVE:
        return
    IMPORT_ACTIVE = True
    NOTICE = ""
    request("winc/chooseFile", {
        "title": "选择 leek-fund.settings.json（导入指数 / A股 / 基金）",
        "extensions": ["json"],
    }, {"stage": "import_choose"})


def _error_text(error) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)
    return str(error or "")


def handle_response(ctx: dict, message: dict) -> None:
    """处理 Winc 对 showPick / chooseFile / readFile 请求的回复（仅主线程调用）。"""
    global SEARCH_ACTIVE, IMPORT_ACTIVE, NOTICE
    stage = ctx.get("stage")
    error = message.get("error")
    result = message.get("result")
    if not isinstance(result, dict):
        result = {}

    if stage == "pick":
        SEARCH_ACTIVE = False
        if error:
            NOTICE = f"选择中断：{_error_text(error)}"
            render_all()
            return
        if result.get("index") is None:
            return
        items = ctx.get("items") or []
        index = result["index"]
        if not isinstance(index, int) or index < 0 or index >= len(items):
            return
        item = items[index]
        added = add_codes([item["code"]])
        NOTICE = (f'已添加 {item["name"]} ({item["code"]})' if added
                  else f'{item["name"]} 已在自选中')
        render_all()
        return

    if stage == "import_choose":
        if error:
            IMPORT_ACTIVE = False
            NOTICE = f"选择文件失败：{_error_text(error)}"
            render_all()
            return
        paths = result.get("paths")
        if not isinstance(paths, list) or not paths:
            IMPORT_ACTIVE = False
            return
        path = str(paths[0])
        request("winc/readFile", {"path": path}, {"stage": "import_read", "path": path})
        return

    if stage == "import_read":
        IMPORT_ACTIVE = False
        if error:
            NOTICE = f"读取文件失败：{_error_text(error)}"
            render_all()
            return
        text = result.get("text")
        if not isinstance(text, str) and isinstance(result.get("base64"), str):
            try:
                text = base64.b64decode(result["base64"]).decode("utf-8", "replace")
            except (ValueError, UnicodeDecodeError):
                text = ""
        if not isinstance(text, str) or not text:
            NOTICE = "导入失败：文件内容为空或不是 UTF-8 文本"
            render_all()
            return
        codes = parse_leekfund(text)
        if not codes:
            NOTICE = "未找到可导入的指数 / A股 / 基金代码"
            render_all()
            return
        existing = set(current_watchlist().split(","))
        fresh = [c for c in codes if c not in existing]
        added = add_codes(codes)
        counts = {"Index": 0, "A Stock": 0, "Fund": 0}
        for code in fresh:
            counts[_group_of(code)] += 1
        NOTICE = (f"导入 LeekFund：新增 {added} 项"
                  f"（指数 {counts['Index']} / A股 {counts['A Stock']} / 基金 {counts['Fund']}）"
                  + (f"，已有 {len(codes) - added} 项跳过" if len(codes) > added else ""))
        render_all()


def main() -> None:
    global INFLIGHT, NOTICE, SEARCH_ACTIVE, IMPORT_ACTIVE
    EXTRA_CODES[:] = load_extra_codes()
    load_catalog_file()
    reader = threading.Thread(target=stdin_reader, daemon=True)
    worker = threading.Thread(target=fetch_worker, daemon=True)
    cataloger = threading.Thread(target=catalog_worker, daemon=True)
    reader.start()
    worker.start()
    cataloger.start()
    CATALOG_JOBS.put(str(SETTINGS.get("relayUrl") or ""))

    next_refresh = time.monotonic()
    try:
        while True:
            now = time.monotonic()

            # 按到达顺序消费行情结果，丢弃过期 generation
            while True:
                try:
                    generation, quotes = RESULTS.get_nowait()
                except queue.Empty:
                    break
                if generation == GENERATION:
                    INFLIGHT = False
                    QUOTES[:] = quotes
                    render_all()
                    update_status()

            if now >= next_refresh:
                request_refresh()
                next_refresh = now + _interval()

            try:
                message = INBOX.get(timeout=0.2)
            except queue.Empty:
                continue
            if message is None or message.get("method") == "winc/exit":
                break

            method = message.get("method")
            params = message.get("params") or {}
            if method is None:
                # 对 showPick 等请求的 JSON-RPC 回复
                ctx = PENDING.pop(message.get("id"), None)
                if ctx is not None:
                    handle_response(ctx, message)
                continue
            if "id" in message:
                # 防御性：若 Winc 发来带 id 的请求，按相同 id 回复
                send({"jsonrpc": "2.0", "id": message["id"], "result": True})

            if method in ("winc/initialize", "winc/settingsChanged"):
                raw = params.get("settings") if isinstance(params.get("settings"), dict) \
                    else (params if method == "winc/settingsChanged" else None)
                _apply_settings(raw)
                next_refresh = time.monotonic() + _interval()
                request_refresh(force=(method == "winc/settingsChanged"))
                if method == "winc/settingsChanged":
                    update_status()
            elif method == "winc/pageOpened":
                page = params.get("page")
                if page:
                    OPEN_PAGES.add(page)
                    render_all()
                    if not QUOTES:
                        request_refresh()
            elif method == "winc/pageClosed":
                page = params.get("page")
                if page:
                    OPEN_PAGES.discard(page)
            elif method == "winc/click":
                click_id = str(params.get("id") or "")
                if click_id == "refresh":
                    next_refresh = time.monotonic() + _interval()
                    request_refresh()
                elif click_id == "search":
                    start_pick(None)
                elif click_id == "import":
                    start_import()
                elif click_id in _GROUP_BY_ID:
                    start_pick(_GROUP_BY_ID[click_id])
                elif click_id.startswith("move:up:") or click_id.startswith("move:down:"):
                    _, verb, raw = click_id.split(":", 2)
                    move_code(_code_from_id(raw), -1 if verb == "up" else 1)
                elif click_id.startswith("del:"):
                    remove_code(_code_from_id(click_id[4:]))
    except Exception as exc:
        # 管道已被 Winc 关闭或出现内部错误：只写 stderr，绝不污染 stdout
        print(f"winc-fund-watch: {exc}", file=sys.stderr)
    finally:
        STOP.set()
        JOBS.put(None)
        CATALOG_JOBS.put(None)


if __name__ == "__main__":
    main()
