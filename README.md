# Lark 查岗机器人

每天在配置的北京时间区间内（避开吃饭时间）随机挑一个时间，在群里 @所有人 查岗；
按 Lark 表格中的当月排班表判断此刻谁当班；等待回复窗口（默认 30 分钟）结束后，
把「当班名单 + 未回复的人（带 @）」通过自定义机器人 webhook 发出汇总。
管理员在群里 @机器人 可随时触发一次查岗。

## 文件

| 文件 | 说明 |
|---|---|
| `main.py` | 主程序：调度、查岗流程、管理员触发、汇总 |
| `lark_api.py` | Lark 开放平台接口封装、webhook 发送、英文名→账号匹配 |
| `roster.py` | 排班表解析与当班判断（纯逻辑） |
| `config.example.yaml` | 配置模板，复制为 `config.yaml` 使用 |
| `requirements.txt` | 依赖 |

## 一、在 Lark 开发者后台创建应用

1. 打开 https://open.larksuite.com/app → 创建**企业自建应用**，记下 `App ID`、`App Secret`。
2. **添加应用能力 → 机器人**。
3. **权限管理** 中开通以下权限（名称以后台显示为准）：

   | 权限 | 用途 |
   |---|---|
   | `im:message:send_as_bot` 以应用的身份发消息 | 在群里 @所有人 查岗 |
   | `im:message.group_msg` 获取群组中所有消息 | 读取查岗后群里谁发了消息/截图（**必需**） |
   | `im:message.group_at_msg` 接收群聊中@机器人消息事件 | 管理员 @机器人 触发查岗 |
   | `im:chat:readonly` 获取群组信息 / `im:chat.members:read` 获取群成员 | 把排班表英文名匹配成群成员账号 |
   | `sheets:spreadsheet:readonly` 查看电子表格 | 读取排班表 |

4. **事件与回调 → 事件配置**：订阅方式选择 **使用长连接接收事件**，添加事件
   `im.message.receive_v1`（接收消息）。长连接不需要公网 IP/域名。
   > 必须先把程序跑起来（`python main.py`）建立过一次连接，后台才允许保存“长连接”方式。
5. **版本管理与发布** → 创建版本并发布（权限变更后都需要重新发布）。

## 二、群和表格的准备

1. 把机器人拉进查岗群。群设置里确认 **“谁可以 @所有人”** 允许机器人（或设为所有人），否则 @所有人 会失败。
2. 给机器人开通表格访问权限：打开排班表 → 右上角 `…` → **添加文档应用**（或“更多 → 添加应用”）→ 选择本应用，给“可阅读”权限。
   工作表被锁定（截图里的锁图标）不影响读取。
3. 表格 token：表格 URL `https://xxx.larksuite.com/sheets/shtXXXXXX` 中 `/sheets/` 后面的部分。
   如果是知识库里的表格（URL 为 `/wiki/...`），需要用表格本身的 token，而不是 wiki token。
4. 汇总 webhook：在接收汇总的群里 设置 → 群机器人 → 添加**自定义机器人**，复制 webhook 地址；
   如果开启了“签名校验”，把密钥填到 `summary.webhook_secret`。
   > 汇总里 @ 某人，只有这个人也在 webhook 所在群时才会真正提醒到他。

## 三、配置

```bash
cp config.example.yaml config.yaml
```

重点项：

- `spreadsheet.sheet_title_format`：每月工作表名，默认 `"{month}月{year} 排班表"`，对应截图中的“12月2026 排班表”；1~9 月会同时匹配“1月”和“01月”。
- `chat_id`：查岗群 ID，填好 app_id/secret 后运行 `python main.py --list-chats` 即可查到。
- `check.windows` / `check.exclude`：随机查岗区间和吃饭时间（北京时间），可写多段。
- `check.reply_window_minutes`：回复窗口，默认 30。
- `check.times_per_day`：每天随机查岗次数，默认 1；多次时任意两次间隔不小于 `check.min_gap_minutes`（默认且最少 60 分钟）。区间放不下时尽量多排并在日志警告。
- `check.per_window`：设为 `true` 时，每个 `windows` 时段各随机查岗一次（避开 `exclude`，同样遵守最小间隔），`times_per_day` 不再生效。例如上午、下午各一次：

  ```yaml
  check:
    windows:
      - ["10:00", "12:00"]
      - ["15:00", "18:00"]
    exclude:
      - ["12:00", "13:00"]
      - ["16:00", "17:00"]
    per_window: true
  ```
- `exempt_users`：免检人员英文名，不参与统计。
- `admins`：可以 @机器人 触发查岗的人（英文名或 open_id）。
- `summary.webhook_url`：汇总推送地址。
- `summary.webhook_url`：只用于查岗结果汇总。
- `summary.plan_webhook_url`：专门推送“今日查岗安排”（每天 00:00 发当天随机查岗时间）；留空则不推送。
- `spreadsheet.rest_codes`：休息/请假代码（休、年假、事假、病假、调休等），不算当班，也不会提示未识别。
- `shifts`：班次表，已按你给的班次填好，调整班次只改这里。

### 英文名如何对应到 Lark 账号

排班表里只有英文名，程序按以下顺序匹配群成员：

1. `user_map` 里手动配置的 `英文名: ou_xxx`；
2. 群成员显示名与英文名完全相同（不区分大小写）；
3. 群成员显示名中包含该英文名这个词，例如 “李四 lisi”、“lisi(李四)”，且只有一人匹配。

部署前先跑一次 `python main.py --dry-run`，会列出此刻当班人员以及每人匹配到的 open_id，
显示“未匹配到群成员”的，在 `user_map` 中补上。没匹配上的人在汇总里会单独提示，并按未回复处理。

## 四、规则说明

- **当班判断**：以查岗发出的时刻为准。班次属于表格里所写的那一天；结束时间早于开始时间的班次（J1~S1）跨零点到次日，
  所以程序会同时看今天和昨天两列，昨天的夜班此刻还没结束也算当班。每月 1、2 号会额外读取上个月的表。
- **按人员时区计算**：每个人那一行下方的合并单元格写着地区（北京时间 / 亚美时间 / 泰国时间 / 塞尔维亚时间 / 离职），
  程序按 `regions` 里的关键字匹配时区，班次时间按该人员本地时间计算。例如 Beau 写“亚美时间”、排 D1，
  就是亚美尼亚当地 10:00-19:00（北京 14:00-23:00）。“离职”的人不参与统计；没写地区的人按 `check.timezone`。
  `--dry-run` 会列出每个人识别到的地区。汇总里外地班次会同时显示当地时间和北京时间。
- **T1~Z1**（00:00~06:00 开始）按“表格当天的凌晨”开始计算，例如 12/5 写 T1 表示 12/5 00:00-09:00。
- `休`、`年假` 等 `rest_codes` 里的代码和空白不算当班；表中出现 `shifts` 里没有的代码，会在日志和汇总里提示。
- **算作回复**：查岗消息发出后到截止前，在群里发过任意消息（默认）；`require_image: true` 时必须是图片或带图片的富文本。
- 同一时间只会进行一轮查岗；查岗中管理员再次 @机器人 会被告知稍后再试。
- 每天的随机时间写入 `state.json`，程序当天重启不会重复查岗。当天启动时已过区间则从明天开始。
- 出错（如找不到当月工作表）时会通过 webhook 发出“查岗机器人异常”。

## 五、部署（Ubuntu）

以下以 Ubuntu 20.04 / 22.04 / 24.04 为例，部署到 `/opt/online-check`。

```bash
# 1. 系统依赖（Ubuntu 20.04 自带 Python 3.8，需 3.9+，可装 python3.9 / 用 deadsnakes 源）
sudo apt update
sudo apt install -y git python3 python3-venv python3-pip

# 2. 拉代码
sudo git clone https://github.com/userreksai/online-check.git /opt/online-check
sudo chown -R $USER:$USER /opt/online-check
cd /opt/online-check

# 3. 虚拟环境和依赖
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# 4. 配置（config.yaml 已在 .gitignore 中，不会被提交）
cp config.example.yaml config.yaml
chmod 600 config.yaml
nano config.yaml

# 5. 验证
./venv/bin/python main.py --list-chats    # 查 chat_id 填回 config.yaml
./venv/bin/python main.py --dry-run       # 看当班人员和账号匹配，不发消息
./venv/bin/python main.py --send-plan     # 把今天的查岗时间发到 plan_webhook_url（测试）
./venv/bin/python main.py --check-now     # 实际跑一轮（会等回复窗口结束再发汇总）
```

查岗时间、汇总时间按 `check.timezone`（默认 Asia/Shanghai），各人员班次按其地区时区计算，服务器系统时区是 UTC 也没关系；
只需保证服务器时间准确（`timedatectl` 查看 `System clock synchronized: yes`）。

### 用 systemd 常驻

`sudo nano /etc/systemd/system/online-check.service`，`User=` 改成你的用户名：

```ini
[Unit]
Description=Lark duty check bot
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
WorkingDirectory=/opt/online-check
ExecStart=/opt/online-check/venv/bin/python main.py -c config.yaml
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now online-check
sudo systemctl status online-check
journalctl -u online-check -f          # 实时日志（也会写到 /opt/online-check/duty_check.log）
```

### 更新代码

```bash
cd /opt/online-check && git pull && ./venv/bin/pip install -r requirements.txt
sudo systemctl restart online-check
```

## 六、其他系统（Windows / macOS）

需要 Python 3.9+。

```bash
cd online-check
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp config.example.yaml config.yaml   # 然后编辑

python main.py --list-chats       # 查 chat_id
python main.py --dry-run          # 验证读表、当班、账号匹配（不发消息）
python main.py --check-now        # 实际跑一次完整查岗（会等待回复窗口后发汇总）
python main.py                    # 常驻运行
```

### 如果长连接不可用

把 `admin_trigger.mode` 改为 `poll`，程序会每 15 秒拉取一次群消息来识别管理员 @机器人，
不需要配置事件订阅（仍需 `im:message.group_msg` 权限）。`off` 则只做定时查岗。

## 常见问题

| 现象 | 处理 |
|---|---|
| 读表格报无权限 | 表格没有“添加文档应用”给本应用 |
| 发送查岗消息失败 | 机器人不在群里，或群设置不允许机器人 @所有人 |
| 拉取消息报无权限 | 没开通“获取群组中所有消息”或未重新发布版本 |
| 找不到工作表 | 检查 `sheet_title_format` 和实际工作表名称 |
| 有人回复了却被列为未回复 | 该人英文名没匹配到账号，跑 `--dry-run` 查看并补 `user_map` |
