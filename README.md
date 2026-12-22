# B 站 UP 主订阅下载器（匿名访问）

Docker 常驻容器每天定时检查订阅 UP 主的新投稿，下载到本地 `rw/<UID>/`。默认使用 B 站匿名接口，不需要账号 Cookie；匿名接口持续受限时可选配置 Cookie。充电专属、试看及其他标记为付费的视频会跳过。

## 配置与启动

1. 将 `.env.example` 复制成 `.env`，编辑 UID：
   ```dotenv
   BILIBILI_UP_UIDS=UID,UID
   ```
   多个 UID 用英文逗号分隔。UID 可从 UP 主空间链接 `https://space.bilibili.com/数字UID` 获取。
2. 启动容器：
   ```sh
   docker compose up -d --build
   ```
3. 查看日志：
   ```sh
   docker compose logs -f bili
   ```
   文件位于 `rw/<UID>/`，下载进度和去重记录在 `state/`。

默认每天北京时间 **03:00** 检查。首次订阅每位 UP 主下载最新一条免费公开视频；之后只下载新投稿。可以编辑 `config/settings.toml` 修改检查时间、时区和首次下载条数；**修改 UID 请编辑 `.env`**。修改 `config/settings.toml` 后常驻服务会在 30 秒内重读；修改 `.env` 中 UID 或 Cookie 后需运行 `docker compose up -d` 重新创建容器（不必重新构建镜像）。

可先预览但不下载：

```sh
docker compose run --rm bili preview
```

也可以一次检查：

```sh
docker compose run --rm bili once
```

## 设计说明

- 新投稿先进入持久化待处理记录，下载或网络请求失败后会在后续轮次重试。
- 按 WBI 投稿列表、动态投稿、投稿搜索、公开空间页顺序尝试匿名发现；412/风控错误不会误判成空列表。公开页最后降级使用 Chromium，不登录、不尝试解验证码。`playwright`/Chromium 首次构建会增加镜像体积。匿名请求全部受限时，可选在 `.env` 配置 `BILIBILI_COOKIE`；留空仍为免登录。Cookie 是账号凭据，请不要贴到聊天、日志或提交到仓库。
- 连续失败时按 15 分钟、30 分钟、1 小时递增间隔重试（最长 6 小时），避免 30 秒轮询造成请求过密；成功后恢复每天一次。
- 下载使用 yt-dlp 与 ffmpeg；输出需通过 ffprobe 时长和视频流核验，疑似试看片段不保存。
- 分页以最近一次记录为止，避免每轮扫描全量历史；初次订阅默认只取最新一条，防止大量补档。
- 请只下载你有权保存的公开内容，并遵守 B 站规则及当地法律。匿名接口可能受地区、网络或平台风控影响；日志会报告失败，后续自动重试。

## 借鉴的 GitHub 项目

- [yt-dlp](https://github.com/yt-dlp/yt-dlp)：B 站视频解析与下载/合并能力；本项目用其下载器，不用全空间扫描来实现定时调度。
- [RSSHub 的 B 站 UP 主投稿路由](https://github.com/DIYgod/RSSHub/blob/master/lib/routes/bilibili/video.ts)：投稿发现、匿名访客 Cookie、WBI 签名和多种接口降级的参考。
- [bili-sync](https://github.com/amtoaer/bili-sync)：较完整的 B 站同步器，支持 UP 主投稿订阅及 Docker，但项目文档的路线是使用用户凭据认证，不符合“尽量免登录”的首要偏好。

默认匿名运行；可选 Cookie 仅用于访问 B 站接口，不会发送到视频 CDN。不会尝试绕过登录或破解验证码。
仅作学习交流使用！
