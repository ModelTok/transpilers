# C++ → Mojo translator: training data

Data for fine-tuning a model that translates C++ (and Python) functions into Mojo. Base code models do
not know Mojo: the base Qwen2.5-Coder-3B scored **0/10** on C++→Mojo (every answer failed to compile)
against 9/10 on C++→Python (`run_heldout_eval.py`, held-out set). The metric that counts is held-out
C++→Mojo pass@1 (`heldout_eval.jsonl`).

## Which files to train on

The pairs were written and checked against **Mojo 1.0.0b1**. Mojo 1.2.0 rejects part of them, so train
on the `*_mojo12` files, which keep only the rows whose Mojo compiles with Mojo 1.2.0:

| File | Rows | What it is |
|---|---|---|
| `train_translation_v2_mojo12.jsonl` | 1,015 of 1,065 | Translation pairs from `train_translation_v2.jsonl` whose output compiles with Mojo 1.2.0. **Use this.** |
| `mojo_acquisition_mojo12.json` | 289 of 1,163 | Mojo examples from `mojo_acquisition.json` that compile with Mojo 1.2.0. **Use this.** |
| `train_translation_v2.jsonl` | 1,065 | All translation pairs: 542 from C++, 523 from Python (`train_translation.jsonl` plus 60 Python pairs). Alpaca schema `{instruction, input, system, output}`, the output one fenced `mojo` block. |
| `train_translation.jsonl` | 1,005 | The first version; every row is also in v2. Variants: `train_translation_nothink.jsonl` (54), `train_translation.think.jsonl` (541, with reasoning). |
| `train_translation_ep_v3.jsonl` | 43 | EnergyPlus routines (also `_nocomment`); all compile with 1.2.0. |
| `mojo_acquisition.json` | 1,163 | Mojo-target material: kernel corpus, Manual/Reference passages, syntax corrections. 605 rows are prose with no code block. |
| `heldout_eval.jsonl` | 14 | Held-out C++→Mojo pairs with test cases. **Never train on it.** |
| `dataset_info.json` | | LLaMA-Factory registry: `cpp_mojo_translation_v2_mojo12` and `mojo_acquisition_mojo12` are the verified sets. |
| `system.txt` | | The transpiler system prompt used in training and evaluation. |

When the rows were built, each translation pair was checked by compiling both sides and comparing them on
about 125 sampled inputs (agreement within 1e-9). That check ran under Mojo 1.0.0b1 and has not been
repeated under 1.2.0: the `*_mojo12` files are checked for compiling only, not for behaviour.

## The Mojo 1.2.0 check (2026-12-01)

```bash
# in Linux or WSL, with a Mojo 1.2.0 pixi environment
export MOJO_CMD="pixi run --manifest-path <repo with Mojo 1.2>/pixi.toml mojo"
python3 scripts/sft/verify_mojo_compile.py data/sft/cpp_mojo/train_translation_v2.jsonl v2_results.jsonl \
    --keep data/sft/cpp_mojo/train_translation_v2_mojo12.jsonl
python3 scripts/sft/verify_mojo_compile.py data/sft/cpp_mojo/mojo_acquisition.json acq_results.jsonl \
    --keep data/sft/cpp_mojo/mojo_acquisition_mojo12.json
```

Each output is built with `mojo build` (an empty `main` is added when there is none); a documentation
fragment with statements at file scope is tried again with those statements moved into `main()`.

- **Fixed in place:** 137 rows across four translation files used `from math import`; Mojo 1.2.0 needs
  `from std.math import`. They were rewritten. In the outputs only; Python inputs keep their imports.
- **Still failing in the translation set (25 distinct outputs):** conversions 1.2 no longer allows
  implicitly (11), renamed or removed names (5), struct fields whose type lacks a required trait (5),
  `len(String)` (2; use `s.byte_length()`), and move-only values never destroyed (2).
- **The acquisition set** fails mostly because it is prose or partial code (unterminated strings,
  undefined names, Markdown backticks), and part of it is pre-1.0 syntax that 1.2 removed (`fn`, `let`,
  `alias`, `owned`/`inout`). Training on it as it is would teach removed syntax.

`docs/cpp_to_mojo_1_2_cheatsheet.html` lists the 1.2 spellings, each compiled with Mojo 1.2.0.

## Train

Gemma 4 12B, QLoRA in 4 bits (fits a 16 GB NVIDIA GPU at a 1,024-token cutoff):

```bash
MODEL=google/gemma-4-12b-it python scripts/sft/train_gemma4_12b.py
# TRANSLATION= and ACQUISITION= pick other files; RUN_NAME= names the output folder under saves/
```

or with LLaMA-Factory from the repository root: `llamafactory-cli train data/sft/cpp_mojo/gemma4_12b_qlora.yaml`
(register the datasets first with `bash scripts/sft/register_datasets.sh`). `sft.yaml` is the older
Qwen config. If translation is under-fitted, train in two phases: acquisition first (1–2 epochs),
then translation from that checkpoint (3–5 epochs, lower learning rate).

## Evaluate

```bash
# serve the checkpoint, point ENDPOINT at it, then:
uv run python scripts/sft/run_heldout_eval.py --tag ft
```
