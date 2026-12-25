# 第三方来源 / Third-party notices

代码是 GPL-3.0-or-later。下面这些有自己的许可。

## 随仓库分发

| 内容 | 位置 | 来源 | 许可 |
| :-- | :-- | :-- | :-- |
| 学习者录音 | `demo/audio/learner-*.wav` | speechocean762，Junbo Zhang 等，Interspeech 2021，[OpenSLR 101](https://www.openslr.org/101/) | CC BY 4.0，原样未改 |
| 句子文本、专家分、说话人年龄；由录音算出的特征 | `eval/features/`、`demo/data/` | 同上，特征由本项目计算 | CC BY 4.0 |
| 打分网络权重 | `eval/heads/` | 本项目在上述数据上训练 | GPL-3.0-or-later；训练数据是 CC BY 4.0 |
| 示范音 | `demo/audio/reference-*.wav` | Kokoro-82M 合成 | 模型是 Apache-2.0 |
| DM Sans、Fraunces 字体 | `webapp/fonts/` | 见目录内许可文件 | SIL OFL 1.1 |
| three.js、three-vrm、marked | `oral_coach/web/vendor/` | 见目录内 README 和许可文件 | MIT |
| 3D 占位模型 `placeholder.vrm` | `oral_coach/web/models/` | pixiv three-vrm 示例模型 | VRM Public License 1.0，文件内标明允许再分发 |

speechocean762 的数据仍归原作者；本项目与原作者没有关系，也没有得到其认可。CC BY 4.0：<https://creativecommons.org/licenses/by/4.0/>

## 安装或运行时才下载，不随仓库分发

| 内容 | 许可 |
| :-- | :-- |
| phonemizer-fork、espeak-ng（文字转音标） | GPL-3.0-or-later |
| `facebook/wav2vec2-lv-60-espeak-cv-ft`（语音模型） | Apache-2.0 |
| faster-whisper、Qwen3、Kokoro、FastRTC 等 | MIT / Apache-2.0，以各自发布页为准 |
| Moshi 权重（可选的双向通话） | CC BY 4.0 |
| ECDICT（离线词典） | MIT |

## 特意不带的

- **Live2D**：Cubism Core 是专有软件，Cubism Framework 有单独的许可，不适合和 GPL 代码一起分发。要用请自己下载，见 `webapp/vendor/README.md`。
- **角色立绘和模型**：各有作者，不能代为授权。仓库里的头像图标是自己画的。
