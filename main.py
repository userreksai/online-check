"""Lark 查岗机器人

用法：
  python main.py                    # 常驻运行：每天随机时间查岗 + 管理员 @机器人 触发
  python main.py --dry-run          # 只读：打印此刻当班人员、英文名映射结果、今天的随机时间示例，不发消息
  python main.py --list-chats       # 列出机器人所在的群和 chat_id
  python main.py --send-plan        # 把今天的查岗时间发到 plan_webhook_url（测试）
  python main.py --check-now        # 立刻执行一次完整查岗（会真的 @所有人 并发汇总），结束后退出
  python main.py -c other.yaml ...  # 指定配置文件
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import random
import re
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import yaml

from lark_api import LarkAPI, LarkError, NameResolver, send_webhook
from roster import (DEFAULT_REST_CODES, Duty, Roster, normalize_regions, on_duty_at, parse_hhmm, parse_roster,
                    parse_shift_defs, resolve_region)

log = logging.getLogger("duty")


# ====================== 配置 ======================
class Config:
    def __init__(self, path: str):
        with open(path, "r", encoding="utf-8") as f:
            c = yaml.safe_load(f) or {}
        self.raw = c
        lk = c["lark"]
        self.app_id = lk["app_id"]
        self.app_secret = lk["app_secret"]
        self.base_url = lk.get("base_url", "https://open.larksuite.com")

        sp = c["spreadsheet"]
        self.sheet_token = sp["token"]
        self.sheet_title_format = sp.get("sheet_title_format", "{month}月{year} 排班表")
        self.name_header = sp.get("name_header", "英文名")
        self.rest_codes = [str(x) for x in (sp.get("rest_codes") or DEFAULT_REST_CODES)]

        self.chat_id = c["chat_id"]

        ck = c.get("check", {})
        self.tz = ZoneInfo(ck.get("timezone", "Asia/Shanghai"))
        self.reply_minutes = int(ck.get("reply_window_minutes", 30))
        self.windows = [tuple(w) for w in ck.get("windows", [["10:00", "19:00"]])]
        self.excludes = [tuple(w) for w in ck.get("exclude", [["12:00", "13:00"]])]
        self.times_per_day = max(1, int(ck.get("times_per_day", 1)))
        # true = 每个 windows 时段各随机查岗一次（此时忽略 times_per_day）
        self.per_window = bool(ck.get("per_window", False))
        # 同一天多次查岗之间的最小间隔（分钟），至少 60
        self.min_gap_minutes = max(60, int(ck.get("min_gap_minutes", 60)))
        self.weekdays = set(ck.get("weekdays", [1, 2, 3, 4, 5, 6, 7]))
        self.require_image = bool(ck.get("require_image", False))
        self.mention_all = bool(ck.get("mention_all", True))
        self.message = ck.get("message",
                              "【查岗】请当班同事在 {minutes} 分钟内（{deadline} 前）在本群发送一张工作截图。")
        self.skip_if_nobody = bool(ck.get("skip_if_nobody_on_duty", True))

        self.exempt = [str(x) for x in (c.get("exempt_users") or [])]
        self.admins = [str(x) for x in (c.get("admins") or [])]
        self.user_map = {str(k): str(v) for k, v in (c.get("user_map") or {}).items()}

        at = c.get("admin_trigger", {})
        self.admin_mode = at.get("mode", "ws")
        self.poll_seconds = int(at.get("poll_seconds", 15))

        sm = c.get("summary", {})
        self.webhook_url = sm.get("webhook_url", "")
        self.webhook_secret = sm.get("webhook_secret", "")
        self.summary_in_chat = bool(sm.get("post_in_chat", False))
        self.send_daily_plan = bool(sm.get("send_daily_plan", True))
        # 专门推送“今日查岗安排”的 webhook；为空则不推送
        self.plan_webhook_url = (sm.get("plan_webhook_url") or "").strip()
        self.plan_webhook_secret = sm.get("plan_webhook_secret", "") or ""

        self.shifts = parse_shift_defs(c["shifts"])
        # 地区关键字 -> 时区；每个人按排班表里自己那一行下方写的地区判断班次
        self.regions = normalize_regions(c.get("regions"))
        self.state_file = c.get("state_file", "state.json")
        self.log_file = c.get("log_file", "duty_check.log")


# ====================== 核心 ======================
class DutyBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.api = LarkAPI(cfg.app_id, cfg.app_secret, cfg.base_url)
        self.check_lock = threading.Lock()
        self._resolver: Optional[NameResolver] = None
        self._resolver_at = 0.0
        self._bot_open_id: Optional[str] = None

    # ---- 工具 ----
    def now(self) -> dt.datetime:
        return dt.datetime.now(self.cfg.tz)

    def bot_open_id(self) -> str:
        if not self._bot_open_id:
            self._bot_open_id = self.api.bot_open_id()
            log.info("机器人 open_id = %s", self._bot_open_id)
        return self._bot_open_id

    def resolver(self, force: bool = False) -> NameResolver:
        if force or not self._resolver or time.time() - self._resolver_at > 600:
            members = self.api.list_chat_members(self.cfg.chat_id)
            self._resolver = NameResolver(members, self.cfg.user_map)
            self._resolver_at = time.time()
            log.info("已加载群成员 %d 人", len(members))
        return self._resolver

    def admin_ids(self) -> Set[str]:
        r = self.resolver()
        ids = set()
        for a in self.cfg.admins:
            oid = r.resolve(a)
            if oid:
                ids.add(oid)
            else:
                log.warning("管理员 %s 无法映射到群成员 open_id（请在 user_map 里配置）", a)
        return ids

    # ---- 排班 ----
    def _month_titles(self, year: int, month: int) -> List[str]:
        """同时尝试“1月2027”和“01月2027”两种写法"""
        fmt = self.cfg.sheet_title_format
        out = []
        for m in (str(month), f"{month:02d}"):
            t = fmt.format(year=year, month=m, mm=f"{month:02d}")
            if t not in out:
                out.append(t)
        return out

    def load_roster(self, when: dt.datetime) -> Roster:
        """读取当月排班；每月 1、2 号再读上个月（上月末的跨夜班，以及时区比北京晚的同事仍在上月最后一天）。"""
        sheets = self.api.list_sheets(self.cfg.sheet_token)
        by_title = {re.sub(r"\s+", "", s.get("title", "")): s for s in sheets}
        months = [(when.year, when.month)]
        if when.day <= 2:
            prev = when.replace(day=1) - dt.timedelta(days=1)
            months.append((prev.year, prev.month))
        roster: Optional[Roster] = None
        for y, m in months:
            titles = self._month_titles(y, m)
            title, sheet = titles[0], None
            for t in titles:
                sheet = by_title.get(re.sub(r"\s+", "", t))
                if sheet:
                    title = t
                    break
            if not sheet:
                if (y, m) == (when.year, when.month):
                    raise LarkError(f"表格中找不到工作表“{'/'.join(titles)}”，现有：{[s.get('title') for s in sheets]}")
                log.warning("找不到上月工作表“%s”，跳过", title)
                continue
            values = self.api.read_sheet(self.cfg.sheet_token, sheet)
            r = parse_roster(values, y, m, self.cfg.name_header)
            log.info("已读取“%s”：%d 人", title, len(r.names))
            roster = r if roster is None else roster.merge(r)
        assert roster is not None
        return roster

    def current_duty(self, when: dt.datetime) -> Tuple[List[Duty], List[str]]:
        roster = self.load_roster(when)
        return on_duty_at(when, roster, self.cfg.shifts, self.cfg.exempt, self.cfg.rest_codes,
                          self.cfg.regions)

    # ---- 一次查岗 ----
    def run_check(self, trigger: str = "定时", trigger_msg_id: Optional[str] = None) -> bool:
        if not self.check_lock.acquire(blocking=False):
            log.info("已有查岗在进行，忽略本次触发（%s）", trigger)
            if trigger_msg_id:
                self._safe(lambda: self.api.reply_text(trigger_msg_id, "已有一轮查岗正在进行，请稍后再试。"))
            return False
        try:
            self._run_check(trigger)
            return True
        except Exception as e:  # noqa
            log.exception("查岗失败")
            self._notify_error(f"查岗失败（{trigger}）：{e}")
            return False
        finally:
            self.check_lock.release()

    def _run_check(self, trigger: str) -> None:
        cfg = self.cfg
        start = self.now()
        duties, unknown = self.current_duty(start)
        if unknown:
            log.warning("无法识别的班次代码（未计入当班）：%s", unknown)
        log.info("[%s] 当班 %d 人：%s", trigger, len(duties), [f"{d.name}({d.code})" for d in duties])

        if not duties and cfg.skip_if_nobody:
            log.info("当前无人当班，跳过本次查岗")
            self._send_summary(start, start, trigger, [], [], {}, unknown, skipped=True)
            return

        deadline = start + dt.timedelta(minutes=cfg.reply_minutes)
        text = cfg.message.format(minutes=cfg.reply_minutes, deadline=deadline.strftime("%H:%M"),
                                  now=start.strftime("%H:%M"))
        if cfg.mention_all:
            text = '<at user_id="all">所有人</at> ' + text
        sent = self.api.send_text(cfg.chat_id, text)
        sent_ms = int(sent.get("create_time") or int(time.time() * 1000))
        log.info("已发送查岗消息，等待 %d 分钟，截止 %s", cfg.reply_minutes, deadline.strftime("%H:%M"))

        time.sleep(max(0, (deadline - self.now()).total_seconds()))

        msgs = self.api.list_messages(cfg.chat_id, sent_ms // 1000, int(deadline.timestamp()) + 1)
        end_ms = int(deadline.timestamp() * 1000)
        replied: Set[str] = set()
        for m in msgs:
            if (m.get("sender") or {}).get("sender_type") != "user" or m.get("deleted"):
                continue
            ct = int(m.get("create_time") or 0)
            if ct < sent_ms or ct > end_ms:
                continue
            if cfg.require_image and not self._has_image(m):
                continue
            replied.add(m["sender"]["id"])

        resolver = self.resolver(force=True)
        ids: Dict[str, Optional[str]] = {d.name: resolver.resolve(d.name) for d in duties}
        missing = [d for d in duties if not ids[d.name] or ids[d.name] not in replied]
        log.info("未回复 %d 人：%s", len(missing), [d.name for d in missing])
        self._send_summary(start, deadline, trigger, duties, missing, ids, unknown)

    @staticmethod
    def _has_image(m: Dict[str, Any]) -> bool:
        t = m.get("msg_type")
        if t == "image":
            return True
        if t == "post":
            c = (m.get("body") or {}).get("content") or ""
            return '"tag":"img"' in c.replace(" ", "") or '"image_key"' in c
        return False

    # ---- 汇总 ----
    def _send_summary(self, start: dt.datetime, deadline: dt.datetime, trigger: str,
                      duties: List[Duty], missing: List[Duty], ids: Dict[str, Optional[str]],
                      unknown: List[str], skipped: bool = False) -> None:
        cfg = self.cfg
        title = f"查岗汇总 {start:%Y-%m-%d %H:%M}（{trigger}）"
        T = lambda s: {"tag": "text", "text": s}  # noqa
        lines: List[List[Dict[str, Any]]] = []
        if skipped:
            lines.append([T("当前排班表中无人当班，本次未发起查岗。")])
        else:
            lines.append([T(f"查岗时间：{start:%H:%M}　回复截止：{deadline:%H:%M}")])
            lines.append([T(" ")])

            # 当班人员：按班次分组，每个班次一行
            lines.append([T(f"📋 当班人员（{len(duties)} 人）")])
            groups: Dict[Tuple[str, str], List[str]] = {}
            for d in duties:
                key = (d.code, duty_span_text(d, cfg.tz))
                groups.setdefault(key, []).append(d.name)
            for (code, span), names in groups.items():
                lines.append([T(f"　• {code}（{span}）{len(names)} 人：{'、'.join(names)}")])
            lines.append([T(" ")])

            missing_names = {d.name for d in missing}
            replied = [d.name for d in duties if d.name not in missing_names]
            if replied:
                lines.append([T(f"✅ 已回复（{len(replied)} 人）：{'、'.join(replied)}")])

            if missing:
                lines.append([T(f"❌ 未回复（{len(missing)} 人）：")])
                for d in missing:
                    if ids.get(d.name):
                        lines.append([T("　• "), {"tag": "at", "user_id": ids[d.name]},
                                      T(f"（{d.name}，{d.code}）")])
                    else:
                        lines.append([T(f"　• {d.name}（{d.code}）[未找到账号]")])
            else:
                lines.append([T("🎉 全部当班人员均已回复")])

            unmapped = [n for n, v in ids.items() if not v]
            if unmapped:
                lines.append([T(" ")])
                lines.append([T("⚠ 以下英文名未能匹配到群成员（按未回复处理，请在 user_map 中配置）：" +
                                "、".join(unmapped))])
        if unknown:
            lines.append([T("⚠ 无法识别的班次代码（未计入当班）：" + "、".join(unknown))])

        if cfg.webhook_url:
            self._safe(lambda: send_webhook(cfg.webhook_url, title, lines, cfg.webhook_secret))
        if cfg.summary_in_chat:
            plain = title + "\n" + "\n".join(
                "".join(e["text"] if e["tag"] == "text" else f'<at user_id="{e["user_id"]}"></at>' for e in ln)
                for ln in lines)
            self._safe(lambda: self.api.send_text(cfg.chat_id, plain))
        log.info("汇总已发送")

    def send_plan(self, day: dt.date, times: List[dt.datetime], note: str = "") -> None:
        """把当天的随机查岗时间发到 summary.plan_webhook_url（为空则不发）"""
        if not self.cfg.plan_webhook_url:
            log.info("未配置 summary.plan_webhook_url，不推送当日查岗安排")
            return
        wd = "一二三四五六日"[day.weekday()]
        title = f"今日查岗安排 {day:%Y-%m-%d}（周{wd}）{note}"
        if times:
            body = (f"今日随机查岗时间：{'、'.join(t.strftime('%H:%M') for t in times)}"
                    f"（北京时间），每次回复窗口 {self.cfg.reply_minutes} 分钟。")
        else:
            body = "今日不安排定时查岗（非查岗日或今日查岗区间已过）。"
        send_webhook(self.cfg.plan_webhook_url, title, [[{"tag": "text", "text": body}]],
                     self.cfg.plan_webhook_secret)
        log.info("已发送当日查岗时间到 plan webhook：%s", [t.strftime("%H:%M") for t in times])

    def _notify_error(self, msg: str) -> None:
        if self.cfg.webhook_url:
            self._safe(lambda: send_webhook(self.cfg.webhook_url, "查岗机器人异常",
                                            [[{"tag": "text", "text": msg}]], self.cfg.webhook_secret))

    @staticmethod
    def _safe(fn) -> None:
        try:
            fn()
        except Exception:  # noqa
            log.exception("发送失败")

    # ====================== 管理员触发 ======================
    def handle_message(self, chat_id: str, sender_id: str, message_id: str,
                       mention_ids: List[str]) -> None:
        if chat_id != self.cfg.chat_id:
            return
        if self.bot_open_id() not in mention_ids:
            return
        if sender_id not in self.admin_ids():
            log.info("非管理员 %s @机器人，忽略", sender_id)
            return
        name = self.resolver().id2name.get(sender_id, sender_id)
        log.info("管理员 %s 触发查岗", name)
        threading.Thread(target=self.run_check, args=(f"管理员 {name} 触发", message_id),
                         daemon=True).start()

    def run_ws(self) -> None:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

        seen: Dict[str, float] = {}

        def on_msg(data: P2ImMessageReceiveV1) -> None:
            try:
                ev = data.event
                msg = ev.message
                if msg.message_id in seen:
                    return
                seen[msg.message_id] = time.time()
                for k in [k for k, v in seen.items() if time.time() - v > 3600]:
                    seen.pop(k, None)
                mentions = [m.id.open_id for m in (msg.mentions or []) if m.id]
                self.handle_message(msg.chat_id, ev.sender.sender_id.open_id, msg.message_id, mentions)
            except Exception:  # noqa
                log.exception("处理消息事件出错")

        handler = (lark.EventDispatcherHandler.builder("", "")
                   .register_p2_im_message_receive_v1(on_msg).build())
        domain = lark.LARK_DOMAIN if "larksuite" in self.cfg.base_url else lark.FEISHU_DOMAIN
        cli = lark.ws.Client(self.cfg.app_id, self.cfg.app_secret, event_handler=handler,
                             domain=domain, log_level=lark.LogLevel.INFO)
        log.info("长连接模式启动，等待管理员 @机器人 …")
        cli.start()  # 阻塞

    def run_poll(self) -> None:
        """不用长连接时的兜底：定时拉群消息，找管理员 @机器人 的消息。"""
        log.info("轮询模式启动（每 %d 秒），等待管理员 @机器人 …", self.cfg.poll_seconds)
        last = int(time.time())
        seen: Set[str] = set()
        while True:
            time.sleep(self.cfg.poll_seconds)
            try:
                now = int(time.time())
                for m in self.api.list_messages(self.cfg.chat_id, last - 5, now):
                    mid = m.get("message_id")
                    if mid in seen or (m.get("sender") or {}).get("sender_type") != "user":
                        continue
                    seen.add(mid)
                    mentions = [x.get("id") for x in (m.get("mentions") or [])]
                    self.handle_message(self.cfg.chat_id, m["sender"]["id"], mid, mentions)
                last = now
                if len(seen) > 5000:
                    seen.clear()
            except Exception:  # noqa
                log.exception("轮询消息出错")


# ====================== 每日随机调度 ======================
def allowed_minutes(cfg: Config, windows: Optional[List[tuple]] = None) -> List[int]:
    allow: Set[int] = set()
    for a, b in (cfg.windows if windows is None else windows):
        allow |= set(range(parse_hhmm(a), parse_hhmm(b)))
    for a, b in cfg.excludes:
        allow -= set(range(parse_hhmm(a), parse_hhmm(b)))
    return sorted(allow)


def plan_day(cfg: Config, day: dt.date, after: Optional[dt.datetime] = None) -> List[dt.datetime]:
    """为某天随机挑选 times_per_day 个查岗时间。

    - 只在 windows 内、避开 exclude（吃饭时间）；
    - 任意两次间隔 >= min_gap_minutes（至少 60 分钟），且不短于回复窗口；
    - 区间放不下这么多次时，尽量多排，并在日志里警告。
    per_window=true 时改为每个 windows 时段各随机一次（同样避开 exclude、遵守最小间隔）。
    """
    if day.isoweekday() not in cfg.weekdays:
        return []
    base = dt.datetime.combine(day, dt.time(0, 0), tzinfo=cfg.tz)
    if cfg.per_window:
        return plan_day_per_window(cfg, base, after)
    mins = allowed_minutes(cfg)
    if after is not None:
        mins = [m for m in mins if base + dt.timedelta(minutes=m) > after + dt.timedelta(minutes=1)]
    if not mins:
        return []
    n = cfg.times_per_day
    gap = max(cfg.min_gap_minutes, cfg.reply_minutes + 1)
    ok = lambda p: all(b - a >= gap for a, b in zip(p, p[1:]))  # noqa
    pick: List[int] = []
    if len(mins) >= n:
        for _ in range(3000):
            cand = sorted(random.sample(mins, n))
            if ok(cand):
                pick = cand
                break
    if not pick:
        # 随机抽样没成功：贪心随机挑，尽量排满
        pool = mins[:]
        random.shuffle(pool)
        for m in pool:
            if all(abs(m - x) >= gap for x in pick):
                pick.append(m)
                if len(pick) == n:
                    break
        pick.sort()
        if len(pick) < n:
            log.warning("查岗区间放不下 %d 次（间隔 >= %d 分钟），今天只安排 %d 次", n, gap, len(pick))
    return [base + dt.timedelta(minutes=m, seconds=random.randint(0, 59)) for m in pick]


def plan_day_per_window(cfg: Config, base: dt.datetime,
                        after: Optional[dt.datetime] = None) -> List[dt.datetime]:
    """每个 windows 时段各随机挑一个查岗时间。已经过去的时段（如中途重启）跳过。"""
    gap = max(cfg.min_gap_minutes, cfg.reply_minutes + 1)
    pick: List[int] = []
    for w in sorted(cfg.windows, key=lambda x: parse_hhmm(x[0])):
        mins = allowed_minutes(cfg, [w])
        if after is not None:
            mins = [m for m in mins if base + dt.timedelta(minutes=m) > after + dt.timedelta(minutes=1)]
        mins = [m for m in mins if all(abs(m - x) >= gap for x in pick)]
        if not mins:
            log.warning("时段 %s-%s 今天没有可用的查岗时间，跳过", w[0], w[1])
            continue
        pick.append(random.choice(mins))
    pick.sort()
    return [base + dt.timedelta(minutes=m, seconds=random.randint(0, 59)) for m in pick]


def scheduler_loop(bot: DutyBot) -> None:
    cfg = bot.cfg
    state: Dict[str, Any] = {}
    if os.path.exists(cfg.state_file):
        try:
            with open(cfg.state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:  # noqa
            state = {}

    def save():
        with open(cfg.state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

    while True:
        try:
            now = bot.now()
            today = now.date().isoformat()
            if state.get("date") != today:
                times = plan_day(cfg, now.date(), after=now)
                state = {"date": today, "times": [t.isoformat() for t in times], "done": []}
                save()
                log.info("今日(%s)随机查岗时间：%s", today,
                         [t.strftime("%H:%M:%S") for t in times] or "无（非查岗日或已过窗口）")
                if cfg.send_daily_plan and cfg.plan_webhook_url:
                    bot._safe(lambda: bot.send_plan(now.date(), times))
            for t in state["times"]:
                if t in state["done"]:
                    continue
                if dt.datetime.fromisoformat(t) <= now:
                    state["done"].append(t)
                    save()
                    threading.Thread(target=bot.run_check, args=("定时",), daemon=True).start()
        except Exception:  # noqa
            log.exception("调度出错")
        time.sleep(15)


def duty_span_text(d: Duty, base_tz: dt.tzinfo) -> str:
    """'10:00-19:00'；外地时区再加上地区和北京时间对照，如 '亚美 10:00-19:00，北京 14:00-23:00'"""
    local = f"{d.start:%H:%M}-{d.end:%H:%M}"
    bs, be = d.start.astimezone(base_tz), d.end.astimezone(base_tz)
    if (bs.hour, bs.minute, be.hour, be.minute) == (d.start.hour, d.start.minute, d.end.hour, d.end.minute):
        return f"{d.region} {local}" if d.region and d.region != "北京" else local
    return f"{d.region or '本地'} {local}，北京 {bs:%H:%M}-{be:%H:%M}"


# ====================== 入口 ======================
def setup_logging(path: str) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


def dry_run(bot: DutyBot) -> None:
    now = bot.now()
    print(f"当前北京时间：{now:%Y-%m-%d %H:%M:%S}")
    duties, unknown = bot.current_duty(now)
    r = bot.resolver(force=True)
    print(f"此刻当班 {len(duties)} 人（已排除免检）：")
    for d in duties:
        print(f"  {d.name:<20} {d.code:<4} {duty_span_text(d, bot.cfg.tz)}  -> {r.resolve(d.name) or '⚠ 未匹配到群成员'}")
    if unknown:
        print("无法识别的班次代码：", unknown)
    roster = bot.load_roster(now)
    print("人员地区：")
    for n in roster.names:
        reg = resolve_region(roster.notes.get(n, []), bot.cfg.regions, bot.cfg.tz)
        where = "排除（不计算）" if reg.tz is None else f"{reg.label or '未写地区，按默认'} -> {reg.tz}"
        print(f"  {n:<20} {where}")
    print("管理员：", {a: r.resolve(a) for a in bot.cfg.admins})
    print("免检：", bot.cfg.exempt)
    print("今天随机查岗时间示例：", [t.strftime("%H:%M") for t in plan_day(bot.cfg, now.date())])
    print("机器人 open_id：", bot.bot_open_id())


def main() -> None:
    ap = argparse.ArgumentParser(description="Lark 查岗机器人")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--dry-run", action="store_true", help="只打印当班人员和映射，不发消息")
    ap.add_argument("--list-chats", action="store_true", help="列出机器人所在的群及 chat_id")
    ap.add_argument("--send-plan", action="store_true",
                    help="把今天的查岗时间发到 plan_webhook_url（测试用；已有 state.json 时发送已计划的时间）")
    ap.add_argument("--check-now", action="store_true", help="立即执行一次查岗后退出")
    args = ap.parse_args()

    cfg = Config(args.config)
    setup_logging(cfg.log_file)
    bot = DutyBot(cfg)

    if args.list_chats:
        for ch in bot.api.list_my_chats():
            print(ch.get("chat_id"), ch.get("name"))
        return
    if args.dry_run:
        dry_run(bot)
        return
    if args.send_plan:
        now = bot.now()
        st = {}
        if os.path.exists(cfg.state_file):
            with open(cfg.state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
        if st.get("date") == now.date().isoformat():
            times = [dt.datetime.fromisoformat(t) for t in st.get("times", [])]
            bot.send_plan(now.date(), times, "（测试）")
        else:
            times = plan_day(cfg, now.date())
            bot.send_plan(now.date(), times, "（测试示例，非正式计划）")
        if cfg.plan_webhook_url:
            print("已发送：", [t.strftime("%H:%M") for t in times])
        else:
            print("summary.plan_webhook_url 为空，未发送")
        return
    if args.check_now:
        bot.run_check("手动命令")
        return

    threading.Thread(target=scheduler_loop, args=(bot,), daemon=True).start()
    if cfg.admin_mode == "ws":
        bot.run_ws()
    elif cfg.admin_mode == "poll":
        bot.run_poll()
    else:
        log.info("管理员触发已关闭，仅运行定时查岗")
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
