# Kaikou: an English speaking coach

[中文](README.md) | English

Read a sentence aloud and it marks the words you may have got wrong and hints at the suspicious sounds. You can also chat with an AI in English and get a review afterwards. The interface is in Chinese, for Chinese speakers.

The hard part is scoring: **a machine score is only shown to users after it has been checked against expert scores.**

![Read-aloud scoring: the v in "have" was said as d; machine and experts heard the same and both scored it low](docs/img/demo.png)

## See it run

Needs Node 18 or newer. No GPU, nothing to install.

```bash
node demo/start.mjs
```

Your browser opens a read-aloud walkthrough: hear the model sentence, play a learner's recording, see the score of every word and phoneme, then the review. **The demo plays back recorded results; no model runs.** The audio comes from a public dataset and an open speech synthesiser, see [demo/README.md](demo/README.md).

## Are the scores any good?

Checked on the test split of the public speechocean762 dataset: 2,498 sentences scored by experts. The table shows the correlation between machine and expert scores; 1 means perfect agreement.

| | Sentence | Word | Phoneme | Fluency |
| :-- | --: | --: | --: | --: |
| Pass mark | 0.65 | 0.45 | 0.40 | 0.55 |
| Version 1: speech model probabilities turned straight into scores | 0.602 | 0.411 | 0.456 | 0.432 |
| **Version 2: plus a 100 KB scoring network** | **0.790** | **0.656** | **0.666** | **0.814** |

Version 1 failed, so the app showed no pronunciation scores. Version 2 passed all four, so it may show them. The pass marks were set before the full test run, but after seeing early results on 300 test sentences.

Recompute the table on your own machine, with numpy, in under a minute:

```bash
pip install numpy && python tools/evaluate.py --detail
```

Weak spots:

- Adults reach 0.843, but **children only 0.640**, below the pass mark.
- It misses things: it flags 54 % of the words and 56 % of the phonemes that experts rated poor.
- It raises false alarms: 58 % of flagged phonemes really are poor. Treat a single phoneme as a hint.

Data, training and whether the test set leaked are covered in the [evaluation notes](docs/evaluation.md) (Chinese).

## What was hard

- **A speech model cannot be used as a scorer directly.** It outputs "blank" most of the time and names a phoneme in only one or two frames, so averaging frames is unreliable. Around each phoneme we compare three kinds of explanation: said right, said as one of 57 other sounds, or dropped. The one that explains the audio best wins. See `local_gop` in [`gop.py`](oral_coach/assess/gop.py).
- **A network that did not pass must not slip in.** Each network is stored with its test results. On loading, the engine verifies the file hash, compares the recorded results with the pass marks, and hides scores if they fall short. See [`gate.py`](oral_coach/assess/gate.py).
- **GPUs are expensive, so one runs only while you talk.** Reviews, dictionary and history live on a small server without a GPU. A cloud GPU starts for conversations, stops after 15 idle minutes, and never runs longer than 2 hours.

```text
Web app (phone first; reviews work offline)
  ├── small server  hub/          login, review schedule, dictionary, history. No GPU
  └── GPU engine    oral_coach/   speech recognition, chat, speech synthesis, scoring. On demand
```

## Not there yet

- **Starting the GPU engine from the web page has never worked end to end.** Two attempts on 12 December 2026 both lost the cloud session while installing dependencies, and the page ended in a start-up error. We know the remote session disappeared; we do not know why. Faster failure messages and clean-up were added afterwards, but not verified with another run.
- Scoring speed while a conversation runs on the same GPU has not been measured. On its own it takes about 50 ms per sentence on an L4.
- Free conversation has no reference text: saying "sink" for "think" may count as correct. Reading aloud is not affected.
- Tested only on Mandarin speakers reading aloud. Other accents are unknown.

## Run it yourself

| To | You need | Do |
| :-- | :-- | :-- |
| See the demo | Node 18+ | `node demo/start.mjs` |
| Recompute the evaluation | Python 3.10+, numpy | `python tools/evaluate.py` |
| Retrain the scoring network | plus torch; 1–3 minutes on a CPU | [evaluation notes](docs/evaluation.md) |
| Run the tests | Python 3.11+ | `pip install -e ".[test]" && pytest` |
| Host the small server | Linux, a domain, HTTPS | [docs/deploy.md](docs/deploy.md) |
| Talk to it for real | an L4-class GPU (24 GB) | put the repository in Google Drive, open `oral_coach.ipynb` in Colab and tick `ENABLE_ASSESS` in cell 2. Not re-run on a GPU since this public version was prepared |

## How it was made

Four versions between 10 and 12 December 2026: a chat page inside Colab, 3D character, 2D character, then today's phone web app with pronunciation scoring. I set the direction, the pass marks and the acceptance checks; most of the code was written by several AI agents working in parallel, then reviewed separately and fixed item by item.

## Licence

[GPL-3.0-or-later](LICENSE). Scoring needs `phonemizer` and `espeak-ng` to turn text into phonemes. Both are GPL-3.0, so one licence for the whole repository is the safest choice.

Recordings, features and expert scores come from speechocean762 under CC BY 4.0 and are not covered by the GPL. Character art and Live2D files are not included; the icons are our own. All sources: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
