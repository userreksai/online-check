"""排班表解析 + 当班判断（纯逻辑，不依赖网络，方便单独测试）。"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

# 一天的分钟数
DAY_MIN = 24 * 60


def cell_text(v: Any) -> str:
    """把 Lark 表格单元格的值统一转成字符串。

    Lark 返回的值可能是 str / int / float / None，
    或富文本片段列表 [{"type": "text", "text": "..."}]，或 {"text": "..."}。
    """
    if v is None:
        return ""
    if isinstance(v, list):
        return "".join(cell_text(x) for x in v).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("link") or "").strip()
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def parse_hhmm(s: str) -> int:
    """'07:00' / '7:00' -> 分钟数"""
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def parse_shift_defs(raw: Dict[str, str]) -> Dict[str, Tuple[int, int]]:
    """{'A1': '07:00 - 16:00'} -> {'A1': (420, 960)}；结束 <= 开始 表示跨零点。"""
    out: Dict[str, Tuple[int, int]] = {}
    for code, span in raw.items():
        a, b = re.split(r"\s*[-~～—–]\s*", str(span).strip(), maxsplit=1)
        out[str(code).strip().upper()] = (parse_hhmm(a), parse_hhmm(b))
    return out


_EXCEL_EPOCH = dt.date(1899, 12, 30)


def parse_header_date(v: Any, year: int, month: int) -> Optional[dt.date]:
    """识别表头里的日期：'12/1'、'12-01'、'12月1日'、'2026/12/1'、Excel 序列号等。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 30000 < v < 80000:
        return _EXCEL_EPOCH + dt.timedelta(days=int(v))
    s = cell_text(v)
    if not s:
        return None
    m = re.fullmatch(r"(\d{4})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?", s)
    try:
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?", s)
        if m:
            mm, dd = int(m.group(1)), int(m.group(2))
            y = year
            # 极少见：12 月表里出现 1/1 这种跨年列
            if month == 12 and mm == 1:
                y = year + 1
            elif month == 1 and mm == 12:
                y = year - 1
            return dt.date(y, mm, dd)
    except ValueError:
        return None
    return None


@dataclass
class Roster:
    """by_date[date][英文名] = 班次代码（已大写，如 'D1' / '休'）

    notes[英文名] = 该人员行下方（到下一个人员行之前）各行里出现的文字，
    比如合并单元格里的“亚美时间 10:00（北京时间 14:00）”“离职”，用来判断人员所在地区。
    """
    by_date: Dict[dt.date, Dict[str, str]]
    names: List[str]
    notes: Dict[str, List[str]] = field(default_factory=dict)

    def merge(self, other: "Roster") -> "Roster":
        """self 为当月，other 为相邻月份；日期重叠时以 other 为准，地区备注以 self 为准。"""
        by_date = {d: dict(v) for d, v in self.by_date.items()}
        for d, v in other.by_date.items():
            by_date.setdefault(d, {}).update(v)
        names = list(dict.fromkeys(self.names + other.names))
        notes = dict(other.notes)
        notes.update({k: v for k, v in self.notes.items() if v})
        return Roster(by_date, names, notes)


def parse_roster(values: List[List[Any]], year: int, month: int,
                 name_header: str = "英文名") -> Roster:
    """解析一个月的排班表二维数组。

    找到包含 name_header（默认“英文名”）的那一行作为表头；
    该列右侧能识别成日期的列即日期列；表头之后、英文名非空的行就是人员行。
    """
    header_idx = name_col = -1
    for i, row in enumerate(values):
        for j, v in enumerate(row or []):
            if cell_text(v) == name_header:
                header_idx, name_col = i, j
                break
        if header_idx >= 0:
            break
    if header_idx < 0:
        raise ValueError(f"排班表中找不到表头“{name_header}”")

    header = values[header_idx]
    date_cols: List[Tuple[int, dt.date]] = []
    for j in range(name_col + 1, len(header)):
        d = parse_header_date(header[j], year, month)
        if d:
            date_cols.append((j, d))
    if not date_cols:
        raise ValueError("排班表表头中没有识别到日期列（形如 12/1）")

    by_date: Dict[dt.date, Dict[str, str]] = {d: {} for _, d in date_cols}
    names: List[str] = []
    notes: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for row in values[header_idx + 1:]:
        name = cell_text(row[name_col]) if row and name_col < len(row) else ""
        if not name:
            # 人员行下方的附加行（如绿色的地区合并单元格），把其中文字记到上一个人名下
            if current is not None and row:
                for v in row:
                    t = cell_text(v)
                    if t:
                        notes[current].append(t)
            continue
        if name == name_header:
            current = None
            continue
        names.append(name)
        current = name
        notes.setdefault(name, [])
        for j, d in date_cols:
            code = cell_text(row[j]) if j < len(row) else ""
            code = re.sub(r"\s+", "", code).upper()
            if code:
                by_date[d][name] = code
    return Roster(by_date, names, notes)


# 地区关键字 -> 时区。值写 exclude（或 none/离职/空）表示该人员不参与当班统计
DEFAULT_REGIONS: Dict[str, Optional[str]] = {
    "北京": "Asia/Shanghai",
    "亚美": "Asia/Yerevan",
    "泰国": "Asia/Bangkok",
    "塞尔维亚": "Europe/Belgrade",
    "离职": None,
}

_EXCLUDE_WORDS = {"", "exclude", "none", "null", "skip", "离职", "不计算"}


def normalize_regions(raw: Optional[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """配置里的 regions 转成 {关键字: 时区名 或 None(排除)}，并校验时区名。"""
    if not raw:
        raw = DEFAULT_REGIONS
    out: Dict[str, Optional[str]] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if not key:
            continue
        val = None if v is None or str(v).strip().lower() in _EXCLUDE_WORDS else str(v).strip()
        if val:
            ZoneInfo(val)  # 时区名写错时直接报错
        out[key] = val
    return out


@dataclass
class Region:
    label: str                      # 匹配到的关键字，如“亚美”；没识别到时为 ""
    tz: Optional[dt.tzinfo]         # None 表示排除（离职）


def resolve_region(texts: Iterable[str], regions: Dict[str, Optional[str]],
                   default_tz: dt.tzinfo) -> Region:
    """在人员下方的文字里找地区关键字，找不到用默认时区。

    取文字中最先出现的关键字：“亚美时间 10:00（北京时间 14:00）”里括号中的“北京”只是参考，按“亚美”算。
    """
    for t in texts:
        compact = re.sub(r"\s+", "", t)
        hits = [(compact.find(k), -len(k), k) for k in regions if k in compact]
        if hits:
            k = min(hits)[2]
            tzname = regions[k]
            return Region(k, ZoneInfo(tzname) if tzname else None)
    return Region("", default_tz)


# 表示休息/请假的代码：不算当班，也不会作为“无法识别的班次”提示
DEFAULT_REST_CODES = ("休", "休息", "年假", "事假", "病假", "调休", "婚假", "产假", "陪产假",
                      "丧假", "公休", "OFF", "0", "-", "/")


@dataclass
class Duty:
    """start / end 为该人员所在地区的本地时间"""
    name: str
    code: str
    start: dt.datetime
    end: dt.datetime
    region: str = ""

    def span(self) -> str:
        return f"{self.start:%m/%d %H:%M}-{self.end:%m/%d %H:%M}"


def on_duty_at(now: dt.datetime, roster: Roster,
               shifts: Dict[str, Tuple[int, int]],
               exempt: Iterable[str] = (),
               rest_codes: Iterable[str] = DEFAULT_REST_CODES,
               regions: Optional[Dict[str, Optional[str]]] = None) -> Tuple[List[Duty], List[str]]:
    """返回 (当班人员列表, 无法识别的班次代码提示)。

    规则：每个人按自己地区的时区计算（地区取自人员行下方的文字，如“亚美时间”；
    没写地区则用 now 的时区；“离职”等配置为排除的地区不参与）。
    班次属于表格里所写的那一天，从当天的本地开始时间起算；
    结束时间 <= 开始时间的班次跨零点，结束在次日。
    因此要同时看本地“今天”和“昨天”两列：昨天的跨夜班此刻仍在进行，也算当班。
    """
    exempt_l = {e.strip().lower() for e in exempt}
    rest = {str(c).strip().upper() for c in rest_codes}
    regions = normalize_regions(regions) if regions is None else regions
    default_tz = now.tzinfo
    region_of: Dict[str, Region] = {}
    found: Dict[str, Duty] = {}
    unknown: List[str] = []

    def reg(name: str) -> Region:
        if name not in region_of:
            region_of[name] = resolve_region(roster.notes.get(name, []), regions, default_tz)
        return region_of[name]

    names = list(dict.fromkeys(n for codes in roster.by_date.values() for n in codes))
    for name in names:
        if name.lower() in exempt_l:
            continue
        r = reg(name)
        if r.tz is None:
            continue
        local_now = now.astimezone(r.tz)
        today = local_now.date()
        for d in (today - dt.timedelta(days=1), today):
            code = roster.by_date.get(d, {}).get(name)
            if not code:
                continue
            if code not in shifts:
                if d == today and code not in rest:
                    unknown.append(f"{name}:{code}")
                continue
            s, e = shifts[code]
            base = dt.datetime.combine(d, dt.time(0, 0), tzinfo=r.tz)
            start = base + dt.timedelta(minutes=s)
            end = base + dt.timedelta(minutes=e if e > s else e + DAY_MIN)
            if start <= local_now < end:
                found[name] = Duty(name, code, start, end, r.label)
    return sorted(found.values(), key=lambda x: (x.start, x.name.lower())), unknown
