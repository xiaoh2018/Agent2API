# Agent2API → Render 免费版 + Backblaze B2 持久化（v2）

前提：Render 账号已有；保活用户自己管；不用飞牛 WebDAV（避免反复写 NAS）。

## v2 改了什么（v1 别用了）
v1 的启动脚本在恢复失败时会「继续启动」，这是数据事故隐患，v2 改为宁可起不来也不带病运行：
- 数据库恢复报错（密钥错、网络错等）→ 直接退出，不拿空库对着已有备份硬跑，避免数据分叉。
- 数据库恢复成功但 `account.key` 没恢复到 → 直接退出。否则程序会生成新钥匙，同步循环再把 B2 里真钥匙覆盖掉，已加密的账号就永远解不开了。
- Litestream 中途挂了 → 整个容器退出让 Render 重启，不静默裸奔（表面正常、实际没在备份最危险）。
- 关机顺序改为先停程序、等几秒让 Litestream 把最后的 WAL 推完、同步钥匙文件，再退出。
- Litestream 配置补 `sign-payload: true` 和 `part-size: 10MB`（B2 分片上传最小 5MB，留余量）。

## 架构
Render 免费服务（512MB，文件系统不持久）
└─ 自定义镜像 = aimodcc/agent2api + Litestream + rclone
   ├─ 启动：先从 B2 恢复全部 *.key → Litestream 恢复 agent2api.db → 再起服务
   ├─ 运行：Litestream 每 1 秒把数据库变更推到 B2（崩溃最多丢约 1 秒）
   └─ *.key 每 10 秒检查，变了才上传到同一桶
Backblaze B2 私有桶（前 10GB 免费，免卡）

## 你要做的
1. 注册/登录 Backblaze，开通 B2 Cloud Storage（免卡）。
2. 建一个 Private 桶，记下桶名和 Endpoint（如 https://s3.us-east-005.backblazeb2.com，region 就是 us-east-005）。桶名全网唯一，建议带随机后缀，如 agent2api-xxxxxx。
3. 桶的 Lifecycle Settings 设为只保留最新版本，避免 Litestream 频繁删改产生大量历史版本吃掉 10GB。
4. Application Keys 新建一把，只允许访问这个桶，Read and Write，勾选 Allow List All Bucket Names（S3 接口需要）。不要用 Master Application Key，S3 接口不接受它。keyID 和 applicationKey 只填 Render 后台，不发聊天；applicationKey 只显示一次，存好。
5. Render 后台填：B2_BUCKET、B2_ENDPOINT、B2_REGION、B2_KEY_ID、B2_APPLICATION_KEY、AGENT2API_ADMIN_USER、AGENT2API_ADMIN_PASSWORD。

## 我来做的
- 把这套文件推到你的 GitHub 仓库，Render 从仓库构建。
- 验收：面板登录、加测试账号/Key、手动重启 Render、重启后账号和 Key 还在、B2 桶里文件在更新、内存不超 512MB。

## 风险
- 512MB 偏紧，插件多了可能 OOM；重启靠 B2 恢复。镜像里已把两个图片内存缓存压到各 32MB（默认各 128MB）。
- 插件文件不在数据库里，重启后可能要重装。
- 脚本已做语法检查和替身模拟测试（首次启动、恢复失败拦截、钥匙缺失拦截、Litestream 挂掉退出、关机同步），但没真正构建运行；第一次部署即实测，重启后账号还在才算完成。

## easy_proxies 代理池 sidecar（2026-12-20 加入）
- 同一容器内本地运行：主池 `http://agent:<密码>@127.0.0.1:2323`（全部节点），美国池 `http://agent:<密码>@127.0.0.1:2324`（启动时按节点名筛美国节点）。
- 每账号固定出口：用户名改成 `agent.<会话名>`，如 `http://agent.account01:<密码>@127.0.0.1:2324`。
- Render 环境变量填 `EASY_PROXIES_SUBSCRIPTION_URL` 和 `EASY_PROXIES_PASSWORD`（只填 Render，不进仓库不发聊天）；不填则 sidecar 自动跳过，Agent2API 照常运行。
- 后台 WebUI 在容器内 9091/9092，不对外暴露。节点健康检查与订阅刷新（6 小时）流量很小，不明显吃 Render 5GB 出站额度。
- 多个订阅：用 `EASY_PROXIES_SUBSCRIPTION_URLS`，多个链接用逗号或换行分隔；主池合并全部订阅，美国池从全部订阅里筛美国节点并去重。单个订阅也可继续用 `EASY_PROXIES_SUBSCRIPTION_URL`。
