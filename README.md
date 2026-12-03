# bili-live

零依赖（仅 Python 3.9+ 标准库）的 B 站直播列表 + IINA 播放 + 终端发弹幕工具。

## 功能
- 记录 B 站 Cookie（权限 `0600` 保存在 `~/.config/bili-live/config.json`，自动补齐 `buvid3`/`buvid4`）
- 管理常看直播间列表，并发拉取实时开播状态与标题
- 自动获取原画直播流并拉起 IINA（或 mpv）播放，自动附带 `Referer` / `User-Agent`
- 终端内直接回车发送弹幕（支持 WBI 签名、自动按长度分段、1 秒节流）

## 快速开始

已完成全局命令软链接（`~/.local/bin/bili-live`），可在任意目录直接运行：

```bash
# 1. 自动从浏览器拉取 B 站 Cookie（支持 Chrome / Firefox / Safari / Edge / Brave / Arc 等）
bili-live cookie pull
# 或指定浏览器：bili-live cookie pull chrome / firefox / safari

# 2. 添加常看直播间（支持链接或房间号，不写 -n 会自动拉主播名）
bili-live add https://live.bilibili.com/21452505
bili-live add 21452505 -n 常用别名

# 3. 启动交互式列表：选房间 -> 自动拉起 IINA -> 终端直接发弹幕
bili-live
```

## 常用子命令
- `bili-live`：交互式直播间列表
- `bili-live cookie pull [browser]`：自动从本地浏览器拉取 Cookie（默认 `auto` 自动检测）
- `bili-live cookie set`：手动设置 Cookie
- `bili-live cookie status`：检查登录状态
- `bili-live list`：查看常看房间开播状态
- `bili-live watch <序号|别名|房间号>`：直接拉起播放并进入发弹幕终端（加 `--no-play` 仅发弹幕）
- `bili-live send <序号|别名|房间号> <弹幕内容>`：单条快速发送
- `bili-live player [auto|iina|mpv|路径]`：查看或切换默认播放器

## 房间内快捷命令
- 直接输入文字回车：发送弹幕
- `/play`：重新拉流并打开播放器
- `/qn` / `/qn 10000`：查看或切换画质
- `/line`：切换 CDN 线路
- `/switch`：返回直播间列表
- `/q`：退出
