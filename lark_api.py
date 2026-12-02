"""Lark 开放平台 REST 接口的最小封装（国际版 open.larksuite.com）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import quote

import requests

log = logging.getLogger("lark")


class LarkError(RuntimeError):
    pass


def col_letter(n: int) -> str:
    """1 -> A, 27 -> AA"""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class LarkAPI:
    def __init__(self, app_id: str, app_secret: str,
                 base_url: str = "https://open.larksuite.com", timeout: int = 20):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._token: Optional[str] = None
        self._token_exp = 0.0
        self._lock = threading.Lock()
        self.s = requests.Session()

    # ---------- 鉴权 ----------
    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_exp - 120:
                return self._token
            r = self.s.post(f"{self.base}/open-apis/auth/v3/tenant_access_token/internal",
                            json={"app_id": self.app_id, "app_secret": self.app_secret},
                            timeout=self.timeout)
            data = r.json()
            if data.get("code") != 0:
                raise LarkError(f"获取 tenant_access_token 失败: {data}")
            self._token = data["tenant_access_token"]
            self._token_exp = time.time() + int(data.get("expire", 7200))
            return self._token

    def _req(self, method: str, path: str, **kw) -> Dict[str, Any]:
        for attempt in range(3):
            headers = {"Authorization": f"Bearer {self.token()}",
                       "Content-Type": "application/json; charset=utf-8"}
            try:
                r = self.s.request(method, f"{self.base}{path}", headers=headers,
                                   timeout=self.timeout, **kw)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                if attempt == 2:
                    raise LarkError(f"{method} {path} 请求失败: {e}") from e
                time.sleep(2 * (attempt + 1))
                continue
            code = data.get("code")
            if code == 0:
                return data
            if code in (99991663, 99991664, 99991661):  # token 失效，刷新重试
                self._token = None
                continue
            if code == 99991400 and attempt < 2:  # 频率限制
                time.sleep(2 * (attempt + 1))
                continue
            raise LarkError(f"{method} {path} 返回错误: code={code} msg={data.get('msg')}")
        raise LarkError(f"{method} {path} 多次重试失败")

    # ---------- 机器人 ----------
    def bot_open_id(self) -> str:
        data = self._req("GET", "/open-apis/bot/v3/info")
        bot = data.get("bot") or data.get("data", {}).get("bot") or {}
        return bot.get("open_id", "")

    # ---------- 表格 ----------
    def list_sheets(self, spreadsheet_token: str) -> List[Dict[str, Any]]:
        data = self._req("GET", f"/open-apis/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query")
        return data.get("data", {}).get("sheets", [])

    def read_sheet(self, spreadsheet_token: str, sheet: Dict[str, Any],
                   max_rows: int = 500, max_cols: int = 80) -> List[List[Any]]:
        grid = sheet.get("grid_properties") or {}
        rows = min(int(grid.get("row_count") or max_rows), max_rows)
        cols = min(int(grid.get("column_count") or max_cols), max_cols)
        rng = f"{sheet['sheet_id']}!A1:{col_letter(cols)}{rows}"
        data = self._req(
            "GET",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values/{quote(rng, safe='!:')}",
            params={"valueRenderOption": "FormattedValue",
                    "dateTimeRenderOption": "FormattedString"},
        )
        return data.get("data", {}).get("valueRange", {}).get("values") or []

    # ---------- 群 / 消息 ----------
    def send_text(self, chat_id: str, text: str) -> Dict[str, Any]:
        body = {"receive_id": chat_id, "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False)}
        data = self._req("POST", "/open-apis/im/v1/messages",
                         params={"receive_id_type": "chat_id"}, json=body)
        return data.get("data", {})

    def reply_text(self, message_id: str, text: str) -> None:
        body = {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)}
        self._req("POST", f"/open-apis/im/v1/messages/{message_id}/reply", json=body)

    def _paginate(self, path: str, params: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
        token = None
        while True:
            p = dict(params)
            if token:
                p["page_token"] = token
            data = self._req("GET", path, params=p).get("data", {})
            for it in data.get("items") or []:
                yield it
            if not data.get("has_more"):
                break
            token = data.get("page_token")
            if not token:
                break

    def list_my_chats(self) -> List[Dict[str, Any]]:
        """机器人所在的群列表，用来查 chat_id"""
        return list(self._paginate("/open-apis/im/v1/chats", {"page_size": 100}))

    def list_chat_members(self, chat_id: str) -> List[Dict[str, Any]]:
        """返回 [{'member_id': 'ou_xxx', 'name': '张三 zhangsan'}, ...]"""
        return list(self._paginate(f"/open-apis/im/v1/chats/{chat_id}/members",
                                   {"member_id_type": "open_id", "page_size": 100}))

    def list_messages(self, chat_id: str, start_ts: int, end_ts: int) -> List[Dict[str, Any]]:
        """拉取群里 [start_ts, end_ts]（秒）之间的消息。需要“获取群组中所有消息”权限。"""
        return list(self._paginate("/open-apis/im/v1/messages", {
            "container_id_type": "chat", "container_id": chat_id,
            "start_time": str(start_ts), "end_time": str(end_ts),
            "sort_type": "ByCreateTimeAsc", "page_size": 50,
        }))


# ---------- 自定义机器人 webhook ----------
def send_webhook(url: str, title: str, lines: List[List[Dict[str, Any]]],
                 secret: str = "", timeout: int = 15) -> None:
    """发送富文本(post)消息到群自定义机器人。

    lines 是段落列表，每段是元素列表，如
      [{"tag": "text", "text": "未回复："}, {"tag": "at", "user_id": "ou_xxx"}]
    """
    body: Dict[str, Any] = {
        "msg_type": "post",
        "content": {"post": {"zh_cn": {"title": title, "content": lines}}},
    }
    if secret:
        ts = str(int(time.time()))
        key = f"{ts}\n{secret}".encode("utf-8")
        sign = base64.b64encode(hmac.new(key, b"", digestmod=hashlib.sha256).digest()).decode()
        body["timestamp"] = ts
        body["sign"] = sign
    r = requests.post(url, json=body, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        raise LarkError(f"webhook 返回非 JSON: HTTP {r.status_code}")
    code = data.get("code", data.get("StatusCode", 0))
    if code not in (0, None):
        raise LarkError(f"webhook 发送失败: {data}")


# ---------- 英文名 -> open_id ----------
class NameResolver:
    """把排班表里的英文名映射到 Lark 用户 open_id。

    优先级：
      1. config.yaml 的 user_map 手动映射（不区分大小写）
      2. 群成员显示名与英文名完全相同（不区分大小写）
      3. 群成员显示名里含有该英文名这个“单词”，例如显示名 “张三 zhangsan” / “zhangsan(张三)” /
         “中心-Kwen（10:00-19:00）” / “中心 - 北欧 10:00-19:00B（Beiou）”
         —— 仅当只有一个群成员匹配时才采用，避免误判
         先按完整单词（可含 . _ -，如 zhang.san）匹配，匹配不到再按拆开后的片段匹配
    """

    # 连续的英文/数字，中间允许 . _ - 连接；前后的标点、中文、全角括号都不算进去
    _WORD = re.compile(r"[A-Za-z0-9]+(?:[._\-][A-Za-z0-9]+)*")

    def __init__(self, members: List[Dict[str, Any]], overrides: Dict[str, str]):
        self.overrides = {k.strip().lower(): v.strip() for k, v in (overrides or {}).items()}
        self.full: Dict[str, str] = {}
        self.token_hits: Dict[str, set] = {}
        self.part_hits: Dict[str, set] = {}
        self.id2name: Dict[str, str] = {}
        for m in members:
            oid, name = m.get("member_id"), (m.get("name") or "").strip()
            if not oid or not name:
                continue
            self.id2name[oid] = name
            self.full.setdefault(name.lower(), oid)
            for tok in self._WORD.findall(name):
                self.token_hits.setdefault(tok.lower(), set()).add(oid)
                for part in re.split(r"[._\-]", tok):
                    self.part_hits.setdefault(part.lower(), set()).add(oid)

    def resolve(self, name: str) -> Optional[str]:
        k = name.strip().lower()
        if k.startswith("ou_"):
            return name.strip()
        if k in self.overrides:
            return self.overrides[k]
        if k in self.full:
            return self.full[k]
        for table in (self.token_hits, self.part_hits):
            hits = table.get(k) or set()
            if len(hits) == 1:
                return next(iter(hits))
            if len(hits) > 1:
                return None  # 有多人同名，交给 user_map 手动指定
        return None
