# 管理端改版截图夹具（仅开发截图用，禁入生产）

## 为什么有这套东西

2026-11-29 复核发现邀请管理页截图 01 显示「9 人 · 4280.0%」「$$12.50」。
核实结论：**前端格式化代码没错，错的是截图会话用的假数**——

- 后端 contract（`backend/api/admin_invitation.py`）：`conversion_rate` 是比率
  `paid/relations`（0~1，前端 ×100 显示）；`rebate.credited/pending` 是不带 `$`
  的两位小数美元字符串（前端拼一个 `$`）。`accrual_dto` 同口径。
- 旧截图的假数把 `conversion_rate` 写成了已是百分比的 42.8、把 `credited`
  写成了带 `$` 的 "$12.50"，于是前端按 contract 一算就成了 4280.0% 与 $$12.50。
  仓库里本来没有这份 mock，它只活在截图会话里，所以复核时无从查、也无从改。

本夹具把「合 contract、内部自洽」的截图数据落成可复跑的脚本，之后各批截图
都走同一套，不再手写假数。生产库里邀请记录本来就是 0 条，截图不用生产数据。

## 夹具目标值（自洽）

- relations=42、paid_invitees=9 → conversion_rate=0.2143 → 显示 **21.4%**
- rebate credited=12.50、pending=3.20（pending_count=2）→ 显示 **$12.50 / $3.20**
- invitation_codes 共 128 张（active 96、已用 9 次）

## 用法（测试机 muse）

```bash
# 1. 种子库（会删掉旧的 SHOT_DB 再重建）
SHOT_DB=/tmp/b01-statfix/shot.db \
DATABASE_TYPE=sqlite DATABASE_URL=sqlite:////tmp/b01-statfix/shot.db \
SECRET_KEY=<任意长串> ALLOW_EPHEMERAL_SECRET=1 \
smoke-venv/bin/python scripts/dev/admin-shots/seed_invite_shot.py

# 2. 起截图后端（AETRIX_ROLE=api：只跑 HTTP，不启动后台任务）
DATABASE_TYPE=sqlite DATABASE_URL=sqlite:////tmp/b01-statfix/shot.db \
SECRET_KEY=<同一长串> ALLOW_EPHEMERAL_SECRET=1 AETRIX_ROLE=api \
smoke-venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8001

# 3. 起静态+代理（另开一个 shell；先 npm run build 出 dist）
node scripts/dev/admin-shots/serve_shot.mjs 5174

# 4. 截图（Chromium 须在位；SHOT_OUT 改输出路径）
CHROME=/usr/bin/chromium SHOT_OUT=/tmp/b01-statfix/01-retake.png \
node scripts/dev/admin-shots/shot_01.mjs
```

截图完把 PNG 拷回本机 `~/workspace/reports/admin-b01-shots/` 覆盖对应编号。

## 注意

- 管理员账号 `shotadmin` / `ShotAdmin!2026`（或 `SHOT_ADMIN_PASSWORD` 环境变量），
  只活在截图库里，截图后端禁对外暴露。
- `InvitationCode.max_uses` 传 `None` 会被模型 `default=100` 吞掉（实测），
  「不限次数」须直接写 0（见种子脚本注释）；这是既有后端行为，本夹具不改。
- 后端启动时会自动建默认服；种子脚本预先按生产的名字种了「主服」
  （slug='main'），启动时见已存在即跳过自建，顶栏与生产一致。
