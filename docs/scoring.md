# 打分模块参考

给改代码的人看：流程、输出格式、字段含义、显存预算。准不准、怎么检验的，见 [evaluation.md](evaluation.md)。

## 1. 流程

```
音频(16 kHz) ─┬─ faster-whisper（word_timestamps）→ 文本 + 词时间 + 词置信度（自由对话）
              │                                  或 已知文本（跟读）
              ├─ wav2vec2 音素 CTC → 对数后验 (T×V，20 ms/帧)
              │       期望词 → espeak G2P → 期望音素 id
              │       → CTC Viterbi 强制对齐（音素帧、词边界）
              │       → 局部 CTC GOP（每音素：posterior / LPR / LPP / 实际听到的音素）
              │       → 校准：音素分 → 词分 → 句准确度
              │       → 贪心解码（限英语音素）得到每个词“听到的音素串”
              └─ 流利度：词时间 + 能量 VAD
```

## 2. 每句评测 JSON（`oral-coach.assessment.v1`）

```jsonc
{
  "schema": "oral-coach.assessment.v1",
  "utterance_id": "2026-12-11_08-01-02_coach#4",   // <练习会话 id>#<turn 序号>
  "mode": "free",                                   // free（自由对话）| read_aloud（跟读）
  "reference_text": "I think it was great.",        // 期望文本：跟读=给定文本；自由对话=ASR 结果
  "reference_source": "asr",                        // asr | given
  "transcript": "I think it was great.",
  "audio_seconds": 2.48,
  "scores": {"total": 74, "accuracy": 71, "fluency": 82, "completeness": null},   // 0–100；completeness 只在跟读时有
  "validated": false,          // 校准是否通过 speechocean762 门槛；false 时复盘不显示分数
  "words": [
    {"index": 1, "w": "think", "start": 0.42, "end": 0.71,
     "score": 38,                        // 0–100
     "reliable": true,                   // 自由对话：ASR 词置信度 < 0.5 时为 false，不计入 accuracy
     "asr_confidence": 0.93,
     "missed": false,                    // ≥60% 音素被判“删掉”
     "expected_phones": "θ ɪ ŋ k", "heard_phones": "s ɪ ŋ k",
     "issues": ["θ→s"],
     "phonemes": [
       {"ipa": "θ", "heard": "s", "status": "substituted", "score": 12,
        "posterior": 0.031, "lpr": -3.2, "lpp": -4.1,       // GOP 原始特征
        "start": 0.42, "end": 0.46,
        "alternatives": [{"phone": "s", "p": 0.94}, {"phone": "f", "p": 0.02}, {"phone": "∅", "p": 0.01}]},
       {"ipa": "ɪ", "heard": "ɪ", "status": "ok", "score": 97, …}
     ]}
  ],
  "fluency": {
    "word_count": 5, "token_count": 5, "total_seconds": 2.1, "phonation_seconds": 1.8, "phonation_time_ratio": 0.857,
    "wpm": 142.9, "articulation_wpm": 166.7, "syllables_per_second": 3.3, "mean_length_of_run": 5.0,
    "pauses": {"count": 1, "total_seconds": 0.3, "mean_seconds": 0.3, "max_seconds": 0.3,
               "short_count": 1, "medium_count": 0, "long_count": 0, "mid_clause_count": 1, "per_minute": 28.6,
               "items": [{"after_word": "it", "start": 1.2, "seconds": 0.3, "mid_clause": true}]},
    "fillers": {"count": 0, "per_100_words": 0.0, "items": []},          // {text, start, kind: filled_pause|discourse_marker}
    "untranscribed_hesitations": {"count": 0, "items": []},             // 有声音但没转出词的停顿（多半是 um）
    "repetitions": [],                                                   // {text, start, words}
    "self_corrections": [],                                              // {text, start, kind: fragment|editing_term|retrace}
    "pause_source": "audio+timestamps",
    "score": 82                                                          // 启发式 0–100，未验证前不显示
  },
  "model": {"pronunciation": "facebook/wav2vec2-lv-60-espeak-cv-ft", "pronunciation_license": "Apache-2.0",
            "g2p": "espeak-ng en-us (phonemizer)", "asr": "faster-whisper", "device": "cuda"},
  "calibration": "so762-train300-lv60-v1",
  "timing_ms": {"g2p": 0.4, "model": 18.0, "gop": 41.0, "fluency": 1.1, "total": 62.0},
  "queue_ms": 35.0,
  "warnings": []      // no_scorable_words / alignment_failed_audio_too_short / low_asr_confidence_words_excluded / g2p_phone_not_in_model:...
}
```

- 音素状态：`ok`（期望音素或可接受变体明显胜出）、`weak`（胜出但后验 < 0.5）、`substituted`（别的音素更像）、`deleted`（删掉这个音素更能解释音频）。
- 分数：音素分 = 期望音素（含可接受变体）的局部后验经分段线性映射；词分 = 0.9×平均 + 0.1×最低音素分（权重在 train 上拟合）；句准确度 = 可靠词分按音素数加权平均；总分 = 0.65 准确度 + 0.25 流利度 + 0.10 完整度（缺项按剩余权重归一）。校准文件 `oral_coach/assess/calibration_default.json`，可用 `ORAL_ASSESS_CALIBRATION` 换。
- 跟读接口另外给 精简结构 `{overall, words:[{w, score, phonemes:[{ipa, heard, score}]}], wpm}` 和 `srs: {pass_threshold: 80, passed}`（跟读 ≥ 80 算一次“记得”）。

## 3. 自由对话的局限和缓解

期望文本只能用 ASR 结果，有两个偏差：

1. **ASR 会“纠正”发音**：Whisper 有很强的语言模型，读错时往往仍写出想说的词——这对我们是好事（期望文本还是对的，读错的音素会被 GOP 抓出来）。
2. **读错成另一个真词时会漏判**：把 think 读成 sink，Whisper 可能就写 sink，我们按 sink 打分就是满分。缓解：
   - 每个词带 ASR 置信度，低于 0.5 标 `reliable: false`、不计入准确度（`low_asr_confidence_words_excluded`）；
   - 复盘阶段 LLM 已经在逐句找错（静默笔记）——改写后的句子（`natural`）可以作为新的期望文本**重新评分**（`PronunciationScorer.assess(reference_text=...)` 已支持，接口定稿后接上）；
   - 常见中式发音混淆对（θ/s、ð/d/z、v/w、l/n、r/l、iː/ɪ、词尾辅音脱落）做“最小对”提示：ASR 词和语境更可能的最小对词不一致时提示“你可能想说 think”（下一段做，需要一个小词表）；
   - 跟读和错题开口作答用给定文本，不受影响——发音评分的主要场景放在这里。
3. **口头禅被吞**：Whisper 常常不转写 um/uh。我们用能量 VAD 找“有声音但没有词”的空档，记为 `untranscribed_hesitations`。也可以给 Whisper 加含口头禅的 `initial_prompt` 诱导逐字转写，但会影响主对话的转写，没有默认开启（可实测）。
4. 时间戳精度：Whisper 词边界误差约 0.1 s，CTC 尖峰也不代表真实时长，所以停顿一律用能量 VAD 在词间空档里找最长静音段来确认（只有时间戳时才直接用空档）。

## 4. 流利度指标定义

| 字段 | 定义 |
| :-- | :-- |
| `wpm` | 内容词数（不含口头禅、断词）/ 首词开始到末词结束的时间 |
| `articulation_wpm` | 内容词数 / 发声时间（总时长减去 ≥ 0.25 s 的静音停顿） |
| `syllables_per_second` | 拼写估计的音节数 / 发声时间 |
| `phonation_time_ratio` | 发声时间 / 总时长 |
| `pauses` | 词间 ≥ 0.25 s 的静音（有音频时取空档里最长的低能量段）；短 < 0.5 s、中 0.5–1 s、长 ≥ 1 s；`mid_clause` = 前一个词后面没有标点 |
| `fillers` | um/uh/er/hmm 等一律算；like / you know / I mean / basically / actually / so / well 只在前后有逗号或停顿（或句首 + 逗号）时算 |
| `untranscribed_hesitations` | ≥ 0.4 s 的词间空档里有 ≥ 0.25 s 有声段 |
| `repetitions` | 连续重复 1–3 个词（排除 very very、had had 这类正常叠用） |
| `self_corrections` | 断词（`wen-`）、编辑词（sorry / I mean / no wait）、回溯改说（“to the, to a shop”） |
| `mean_length_of_run` | 两个停顿 / 填充词之间的平均词数 |
| `score` | 启发式：语速 25% + 停顿 30% + MLR 20% + 不流利现象 25% |

## 5. 显存和速度估算（L4，按组件估算，不是实测）

| 组件 | 显存（估） |
| :-- | :-- |
| Qwen3-14B Q4_K_M 权重 | 8.4 GB |
| KV cache（n_ctx 8192，40 层 × 8 KV 头 × 128 × fp16） | 1.3 GB |
| llama.cpp 计算缓冲 + CUDA 上下文 | 0.6–0.9 GB |
| faster-whisper large-v3-turbo fp16 + 缓冲 | 1.8–2.0 GB |
| Kokoro（kokoro-onnx 默认 CPU） | 0 |
| **小计（Coach 全套）** | **约 12–13 GB** |
| wav2vec2-large 音素模型 fp16 权重 | 0.63 GB |
| 推理激活（10 s 音频，inference_mode）+ 缓存分配器余量 | 0.1–0.3 GB |
| torch CUDA 上下文（Coach 模式下 torch 原本没初始化 CUDA） | 0.3–0.5 GB |
| **评测新增** | **约 1.0–1.3 GB** |
| **合计** | **约 14 GB，余量约 8 GB** |

- Duplex（Moshi bf16 约 15.6 GB）时 Coach 的 LLM / Whisper 已经卸载，评测模型也随之卸载（`ModelCoordinator.ensure_duplex_ready`），Duplex 的录音在会后评分。
- `ORAL_ASSESS=auto` 的显存门槛就按这张表算：Coach 13.0 GB、Duplex 15.6 GB，加评测 1.3 GB、余量 1.0 GB。
- 速度：wav2vec2-large 每秒音频约 31 GFLOP，L4 fp16 单句（3–8 s）前向估计 10–30 ms（以 kernel 启动开销为主）；GOP 在 CPU 上 40–100 ms；Whisper 开 `word_timestamps` 额外约 10–30% 的解码时间（要实测，它在对话关键路径上）。合计每句 < 200 ms，远低于 1 秒目标；评分在后台线程，和 LLM 生成抢 GPU 时会慢一些，但不阻塞对话。
