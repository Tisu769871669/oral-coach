# webapp/vendor

这里默认是空的。网页本体不需要任何第三方库，跟读、复盘、复习都不碰这个目录。

只有你想给角色“小汐”接**自己的** Live2D 模型时才要放文件。仓库不带这些文件，原因是：

- `cubism.min.js` 里打包了 Live2D Cubism Framework（Live2D Open Software License），和本仓库的 GPL-3.0 放在一起分发不合适；
- Cubism Core 是 Live2D 的专有软件，只能从官方下载；
- 模型和立绘各有作者，不能替他们授权。

自己启用：

```bash
npm pack pixi.js@8.23.0 untitled-pixi-live2d-engine@1.5.3
# 解包后放成下面三个文件（已被 .gitignore 忽略）
#   pixi/pixi.min.js              ← pixi.js        dist/pixi.min.js
#   pixi/unsafe-eval.min.js       ← pixi.js        dist/packages/unsafe-eval.min.js
#   untitled-pixi-live2d-engine/cubism.min.js  ←   dist/cubism.min.js
```

`unsafe-eval.min.js` 是 PixiJS 官方的无 eval 实现，用了它就不必放宽页面的 CSP。
