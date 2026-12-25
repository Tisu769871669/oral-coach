# 前端（`webapp/`）

手机优先的网页应用。原生 ES modules，不打包：浏览器加载的就是仓库里的文件，不请求任何外部地址。Node 只用来跑演示、测试和打发布戳。

```bash
node ../demo/start.mjs       # 跟读演示，见仓库首页
dev/dev.sh start --fast      # 完整界面 + 假后端：http://127.0.0.1:8790/（口令 oral，数据全是假的）
dev/dev.sh stop

npm ci && npx playwright install chromium
npm test                     # 冒烟测试：手机和桌面两种尺寸
node tools/release.mjs       # 改过前端文件后要跑，更新离线缓存清单
npm run dist                 # 生成上线目录 webapp/dist
```

```text
js/main.js      路由、登录、离线状态
js/api/         所有接口调用只在这里；接口改了只动这一层
js/pages/       每个页面一个文件，review.js 是复盘和跟读
js/call/        通话：字幕、状态、WebRTC
js/stage/       角色形象和口型
dev/            假后端，只用于本地和测试
integration/    真 oral-hub + 真浏览器 + 假引擎的联调测试
```

- 引擎令牌只放内存，不进 URL，不进 localStorage。
- 断网时复习照常：卡片读缓存，自评先存浏览器，联网后补传。
- 假后端不提供 WebRTC，通话页会走文字备用通道。真实语音通话要在显卡引擎上测。
- 角色立绘和 Live2D 模型不在仓库里，默认用自己画的占位头像，见 `vendor/README.md`。
