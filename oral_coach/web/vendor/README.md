# 前端第三方库（本地化，浏览器运行时不访问任何 CDN）

v3 起 `/avatar/` 页面用到的所有 JS 库都随仓库提供，由 FastAPI 在 `/avatar/static/vendor/` 下发，
**浏览器端不再访问 jsDelivr / unpkg / cdnjs 等任何第三方 CDN**（`tests/test_live2d.py` 会扫描
`oral_coach/web/` 保证这一点）。下表文件都是从 npm 官方 registry 下载的**原样**发布文件（未改动），
可用 `npm pack <包名>@<版本>` 解包后比对 SHA-256。

| 目录 / 文件 | npm 包 @ 版本 | 原始路径 | 许可 |
| :--- | :--- | :--- | :--- |
| `three/build/three.module.js` | `three@0.186.0` | `build/three.module.js` | MIT（`three/LICENSE`） |
| `three/build/three.core.js` | `three@0.186.0` | `build/three.core.js` | MIT |
| `three/examples/jsm/loaders/GLTFLoader.js` | `three@0.186.0` | `examples/jsm/loaders/GLTFLoader.js` | MIT |
| `three/examples/jsm/utils/BufferGeometryUtils.js` | `three@0.186.0` | `examples/jsm/utils/BufferGeometryUtils.js` | MIT |
| `three/examples/jsm/utils/SkeletonUtils.js` | `three@0.186.0` | `examples/jsm/utils/SkeletonUtils.js` | MIT |
| `three-vrm/three-vrm.module.min.js` | `@pixiv/three-vrm@3.6.1` | `lib/three-vrm.module.min.js` | MIT（`three-vrm/LICENSE`） |
| `marked/marked.esm.js` | `marked@18.4.1` | `lib/marked.esm.js` | MIT（`marked/LICENSE`） |

SHA-256：

```
9052042d676cb0fdc1ddfefe193053f34b7ac0513a616fdac4535d49987812ea  three/build/three.module.js
9edde002b066a9a05676a6127f67735b62baf399bdea529f2f7e31657da769e6  three/build/three.core.js
131c0f78c01d19368ae495caa65b3adaa10487810a36a05bb5901b769a35ac16  three/examples/jsm/loaders/GLTFLoader.js
9fb63427ce6641fa14fd0baff9cc4d1b5f9c3d85fd084bf2e90e803c44ec1797  three/examples/jsm/utils/BufferGeometryUtils.js
b1632a703206c3d830de9fcbe515696770d04b71a15ee6b50afa6d2c3298c86f  three/examples/jsm/utils/SkeletonUtils.js
461425635022d4aa198911fcfa2a3ef6d38b1b2c8e91caa37b8fc8f1a10d6512  three-vrm/three-vrm.module.min.js
3a488bed1b0b13e29306b669ce92ad8cbaac56671d755231b3768affb1507e89  marked/marked.esm.js
```

## 不在仓库里的

- **PixiJS 和 Live2D 引擎**（`pixi/`、`untitled-pixi-live2d-engine/`）：只有接自己的 Live2D 模型才用得到。引擎文件里打包了 Cubism Framework（Live2D Open Software License），和 GPL-3.0 放在一起分发不合适，所以要自己放，做法见 `webapp/vendor/README.md`。
- **Live2D Cubism Core**：Live2D Inc. 的专有软件。勾选笔记本第 3 格的 `DOWNLOAD_LIVE2D` 后，会从 Live2D 官方地址下载到你自己的 Drive；能不能用以 [Live2D 的条款](https://www.live2d.com/eula/live2d-proprietary-software-license-agreement_en.html) 为准。
- **模型和立绘**：自备。
