"""排班表解析 + 当班判断（纯逻辑，不依赖网络，方便单独测试）。"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
    """by_date[date][英文名] = 班次代码（已大写，如 'D1' / '休'）"""
    by_date: Dict[dt.date, Dict[str, str]]
    names: List[str]

    def merge(self, other: "Roster") -> "Roster":
        by_date = {d: dict(v) for d, v in self.by_date.items()}
        for d, v in other.by_date.items():
            by_date.setdefault(d, {}).update(v)
        names = list(dict.fromkeys(self.names + other.names))
        return Roster(by_date, names)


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
    for row in values[header_idx + 1:]:
        if not row or name_col >= len(row):
            continue
        name = cell_text(row[name_col])
        if not name or name == name_header:
            continue
        names.append(name)
        for j, d in date_cols:
            code = cell_text(row[j]) if j < len(row) else ""
            code = re.sub(r"\s+", "", code).upper()
            if code:
                by_date[d][name] = code
    return Roster(by_date, names)


# 表示休息/请假的代码：不算当班，也不会作为“无法识别的班次”提示
DEFAULT_REST_CODES = ("休", "休息", "年假", "事假", "病假", "调休", "婚假", "产假", "陪产假",
                      "丧假", "公休", "OFF", "0", "-", "/")


@dataclass
class Duty:
    name: str
    code: str
    start: dt.datetime
    end: dt.datetime

    def span(self) -> str:
        return f"{self.start:%m/%d %H:%M}-{self.end:%m/%d %H:%M}"


def on_duty_at(now: dt.datetime, roster: Roster,
               shifts: Dict[str, Tuple[int, int]],
               exempt: Iterable[str] = (),
               rest_codes: Iterable[str] = DEFAULT_REST_CODES) -> Tuple[List[Duty], List[str]]:
    """返回 (当班人员列表, 无法识别的班次代码提示)。

    规则：班次属于表格里所写的那一天，从当天的开始时间起算；
    结束时间 <= 开始时间的班次跨零点，结束在次日。
    因此要同时看“今天”和“昨天”两列：昨天的跨夜班此刻仍在进行，也算当班。
    """
    exempt_l = {e.strip().lower() for e in exempt}
    rest = {str(c).strip().upper() for c in rest_codes}
    tz = now.tzinfo
    today = now.date()
    found: Dict[str, Duty] = {}
    unknown: List[str] = []
    for d in (today - dt.timedelta(days=1), today):
        for name, code in roster.by_date.get(d, {}).items():
            if name.lower() in exempt_l:
                continue
            if code not in shifts:
                if d == today and code not in rest:
                    unknown.append(f"{name}:{code}")
                continue
            s, e = shifts[code]
            base = dt.datetime.combine(d, dt.time(0, 0), tzinfo=tz)
            start = base + dt.timedelta(minutes=s)
            end = base + dt.timedelta(minutes=e if e > s else e + DAY_MIN)
            if start <= now < end:
                found[name] = Duty(name, code, start, end)
    return sorted(found.values(), key=lambda x: (x.start, x.name.lower())), unknown
