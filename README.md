# MiniCPM5-15B-A2.5B field test, run from an Android phone

A test suite for MiniCPM5-15B-A2.5B (OpenBMB API, OpenAI-compatible), written and run entirely on a Samsung Galaxy S26 in Termux. No PC. Every answer is checked automatically: generated code is executed against unit tests, math answers are compared exactly, agent answers are checked against real values read from the phone.

![summary](report/summary-card.png)

## Results (21 Nov 2026, ~900 API calls, 3 repetitions)

- ~180 tok/s streaming, 0.8–1.0 s to first token (from Zagreb)
- Tool-calling agent with real phone tools: 24/24 (thinking off), 23/24 (thinking on)
- Long context needle test: 75/75 up to ~106K real tokens, every depth
- Strict JSON output: 180/180 valid
- Instruction following: 44/45 (off), 45/45 (on)
- Load: 0 errors at 16 parallel users, 771 tok/s aggregate
- Main finding: thinking can run away (failed answers used a median of 11,174 thinking tokens vs 350 for passed ones) and no thinking-budget parameter works yet

Full report: [report/MiniCPM5_Field_Test_Report.pdf](report/MiniCPM5_Field_Test_Report.pdf) (also as .docx), raw summaries: [report/master_report.md](report/master_report.md).

## All reports

| Report | Date | What it covers | Headline |
|---|---|---|---|
| [v1](report/MiniCPM5_Field_Test_Report.pdf) | 21 Nov 2026 | API parameters, code and math, tool-calling agent, robustness, thinking loops, streaming, strict JSON, instruction following, long context, load (~900 calls) | 24/24 agent (thinking off), 75/75 long context to ~106K tokens, 180/180 JSON, 0 errors at 16 parallel users |
| [v2](report/MiniCPM5_Field_Test_Report_v2_2026-11-22.pdf) | 21–22 Nov 2026 | Croatian native-speaker test, agent pass^k (10 reps), what the cloud model costs the phone, GPQA Diamond, AIME 2026, LiveCodeBench, API behaviour on long requests | GPQA Diamond 91.2%, AIME 2026 100% and LiveCodeBench 96.3% of the answers that arrived; long non-streaming requests cut off by the API at ~160–300 s |
| [v3](report/MiniCPM5_Field_Test_Report_v3_2026-11-24.pdf) | 24 Nov 2026 | 2,995 source-verified practical questions (69 branches), bare vs with a Meridian knowledge card, graded by code plus an evidence-bound judge | 34% bare, 62% with a card (lower bounds); Termux and Android Linux 14% → 68% |
| [v4](report/MiniCPM5_Field_Test_Report_v4_2026-11-25.pdf) | 25 Nov 2026 | The v1 answers graded again by a judge that thinks first | Within 2 points of the fast judge (card 48% → 50%); the judge passed 0 of 300 wrong answers |

Reports v2–v4 were shared privately with OpenBMB before the launch, at their request, and published here after MiniCPM5-15B-A2.5B launched on 3 December 2026. Their cover pages still carry the "private until launch" note from that time. The question library, the knowledge cards and the raw GPQA files (dataset terms) are not part of this repository.

## Run it (Termux)

```
pkg install -y python
read -s -p "API key: " K; echo "$K" > ~/.minicpm_key; chmod 600 ~/.minicpm_key; unset K
python minicpm_suite.py steps      # full plan
python minicpm_suite.py all        # everything, about 1-1.5 h
python minicpm_suite.py report     # merge summaries into master_report.md
```

Sections: `params`, `correctness`, `agent`, `robust`, `loops`, `stream`, `json`, `ifeval`, `longctx`, `load`. Python standard library only. Works against any OpenAI-compatible endpoint, including a local `llama-server` (`--base-url http://127.0.0.1:8080/v1 --key-file none --modes default`).

Generated code runs in a temporary folder with a timeout. It is not a full sandbox; the tasks are harmless by design.

`scripts/early/` holds the first standalone scripts (correctness, agent, loop detector) that the suite grew out of.

## Author

Alen Požun · [@termuxSolutions](https://x.com/termuxSolutions) · built with AI assistance · MIT License
