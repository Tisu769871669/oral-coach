# 部署 oral-hub

oral-hub 是常驻的那一半：网页、登录、复习、词典和历史，不需要显卡。只想看效果不用部署，跑 `node demo/start.mjs` 就行。

下面的域名、用户名和路径都是示例。没有 `colab-autolab` 时（它不在本仓库里），一键启动显卡不可用，其余功能照常。

## 1. 安装

```bash
sudo git clone <this repo> /opt/oral-coach && cd /opt/oral-coach
(cd webapp && npm run dist)                       # 生成 webapp/dist，不用装 npm 依赖
cd hub && uv venv .venv && uv pip install -p .venv/bin/python -e .
```

## 2. 配置

把 `hub/deploy/oral-hub.env.example` 复制到 `/etc/oral-hub/oral-hub.env`（权限 600），至少改 `ORAL_HUB_PUBLIC_ORIGIN`。`ORAL_HUB_PASSWORD_HASH` 留空时会进入首次设置：一次性设置码写在 `/var/lib/oral-hub/setup_code.txt`，打开 `/setup` 填设置码并设口令。

## 3. 启动

`hub/deploy/` 里有 systemd 单元示例。服务只监听 `127.0.0.1:8795`，前面要自己放一个带 HTTPS 的反向代理。登录 Cookie 是 `__Host-` 前缀，没有 HTTPS 登不进去。健康检查是 `GET /healthz`。

## 4. 离线词典（可选）

下载 [ECDICT](https://github.com/skywind3000/ECDICT) 的 CSV，用 `hub/scripts/import_ecdict.py` 导入。

## 5. 备份与恢复

- 备份 = SQLite 在线 `.backup` 一致性快照 → `PRAGMA integrity_check` → gzip → `rclone copyto` 到 `gdrive:oral-coach/hub-backups/{daily,weekly}/`；本地和 Drive 都保留 14 份日备、4 份周备（周日）。`ecdict.db` 不备份。
- 录音另外每 6 小时归档到 `gdrive:oral-coach/hub-audio/<session_id>/`；本地超过 90 天且已归档的会删掉本地副本，播放时自动从 Drive 取回。
- 恢复前先确认没有运行中的引擎，暂停备份 timer 并等正在执行的备份退出。用服务账号执行下面的 Bash，先把日期换成目标备份。恢复会回退库内口令和学习数据，旧登录会话会失效。若备份后改过口令，先配置新的 env 哈希再开放访问。

```bash
(
set -euo pipefail
umask 077
data=/var/lib/oral-hub
work=$(mktemp -d "$data/restore.XXXXXX")
echo "恢复工作目录 $work"
rclone copyto gdrive:oral-coach/hub-backups/daily/oral_YYYYMMDD.db.gz "$work/restore.db.gz"
gzip -dc "$work/restore.db.gz" > "$work/restore.db"
[[ $(sqlite3 -readonly "$work/restore.db" 'PRAGMA integrity_check') == ok ]]
sqlite3 -bail "$work/restore.db" 'DELETE FROM auth_sessions'
sudo systemctl stop oral-hub
mkdir "$work/previous"
for f in "$data/oral.db" "$data/oral.db-wal" "$data/oral.db-shm"; do
  if [[ -e "$f" ]]; then mv "$f" "$work/previous/"; fi
done
mv "$work/restore.db" "$data/oral.db"
sudo systemctl start oral-hub
)
```

确认健康检查、重新登录和复盘正常后，恢复备份 timer。若需回滚，先停服务，将当前库及其 WAL、SHM 一起移到另一个空目录，再把工作目录中 `previous/` 的整套文件移回原位。不要混用不同快照的 WAL。
