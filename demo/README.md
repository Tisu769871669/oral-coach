# 演示里的声音和分数

`node demo/start.mjs` 用的是正式网页，加一个只会回放的本地服务。没有模型在跑，也不会录你的音。

| 文件 | 来源 | 许可 |
| :-- | :-- | :-- |
| `audio/learner-*.wav` | [speechocean762](https://www.openslr.org/101/) 测试集第 372、543、1069、2349、2415、2426 句（从 1 数起），原样未改 | CC BY 4.0，Junbo Zhang 等，2021 |
| `audio/reference-*.wav` | 用 [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M)（Apache-2.0，音色 `af_heart`）合成的示范 | 随本仓库 |
| `data/clips.json` | `python tools/build_demo.py` 生成 | 专家分是 CC BY 4.0，其余随本仓库 |

- **机器分**：显卡上算好的特征（`eval/features/test.npz`）加上 `eval/heads/` 的打分网络，和正式引擎走同一段代码。
- **六句是手工挑的**：从读得好到读得差，六位成年说话人。最后一句特意选了机器判断错的。它们不能代表平均水平，平均水平看[评测说明](../docs/evaluation.md)。
- 数据集里一半是儿童。这里只用成年人的录音。
- 除演示和它的复盘外，其他页面的学习数据都是编的，页面顶部有提示。
