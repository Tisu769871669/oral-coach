# GOPT-lite head 20261211-182704-mlp-wav2vec2-lv-60-d8cabb6a

- phoneme model: `facebook/wav2vec2-lv-60-espeak-cv-ft`; arch: `mlp` (selected on dev: mlp 0.818, transformer 0.809)
- train utterances 2200, dev 300, test 2498; seed 762; weights 100 KB; numpy inference 0.419 ms/utt

| metric (test) | PCC | threshold |
| :-- | :-- | :-- |
| phone_pcc | 0.666 | 0.4 |
| word_accuracy_pcc | 0.656 | 0.45 |
| sentence_accuracy_pcc | 0.790 | 0.65 |
| sentence_fluency_pcc | 0.814 | 0.55 |
| sentence_prosodic_pcc | 0.808 |  |
| sentence_total_pcc | 0.807 |  |

- verdict: pronunciation **True**, fluency **True** (needs the full test split, ≥ 2000 utterances; here 2498)
