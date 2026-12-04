"""QLoRA fine-tune of Gemma 4 12B on the prompts mojo-anything's evolve/whole/fill.py sends (build_sft.py's rows).

    python train_gemma4_fill.py --data ep_fill_all.jsonl --out saves/gemma-4-12b-it/lora/ep_fill_v1 [options]
      --adapter DIR    continue from an adapter instead of a new one
      --dpo FILE       preference training on {system, instruction, chosen, rejected} rows instead of --data
      --weight N       repeat the rows whose meta.tier is "verified" N times (default 1)
      --epochs N       default 2          --rank N   default 16        --lr X   default 1e-4 (DPO: 5e-6)
      --max-len N      default 6144: the longest row is 5,784 tokens. Longer rows are left out, never cut.
      --memtest        two steps (16 rows) on the longest rows, print the peak GPU memory, save nothing
      --resume         continue from the last checkpoint in --out (one is saved every 40 steps)

Differences from train_gemma4_12b.py, each a measured cause of the weak first adapter:
  - the prompt is framed as the server frames it: system turn, user turn, and the empty thought block that
    Gemma 4 opens with when thinking is off (the first adapter never saw that block before its answer);
  - the loss counts the answer only (the prompts are some ten times longer than the answers);
  - rows up to 6,144 tokens (2,048 cut most of these prompts).
"""
import argparse, json, os, random, sys, time

ap = argparse.ArgumentParser()
for name, kw in (("--data", {}), ("--out", {"required": True}), ("--adapter", {}), ("--dpo", {}), ("--weight", {"type": int, "default": 1}),
                 ("--epochs", {"type": float, "default": 2.0}), ("--rank", {"type": int, "default": 16}), ("--lr", {"type": float}),
                 ("--max-len", {"type": int, "default": 6144}), ("--memtest", {"action": "store_true"}), ("--resume", {"action": "store_true"}),
                 ("--model", {"default": "google/gemma-4-12b-it"})):
    ap.add_argument(name, **kw)
o = ap.parse_args()
if bool(o.data) == bool(o.dpo):
    sys.exit("give --data or --dpo, one of them")
if os.path.exists(o.out) and not (o.memtest or o.resume):
    sys.exit(f"{o.out} exists")

import torch  # noqa: E402
import trl.kernels.chunked_logprob as chunked  # noqa: E402
from datasets import Dataset  # noqa: E402
from peft import LoraConfig, PeftModel, prepare_model_for_kbit_training  # noqa: E402
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig  # noqa: E402

# the loss makes float32 tiles of this many answer tokens by the vocabulary; the default of 4096 ran out of memory on long answers
chunked.TOKEN_CHUNK_SIZE = 128
TURN_END = "<turn|>\n"
if not torch.cuda.is_available():
    sys.exit("CUDA is not available")
free, total = torch.cuda.mem_get_info()
print(f"{torch.cuda.get_device_name(0)}: {free / 2**30:.1f} of {total / 2**30:.1f} GiB free", flush=True)
torch.cuda.set_per_process_memory_fraction(free / total)  # stop with an error instead of spilling into shared memory
tok = AutoTokenizer.from_pretrained(o.model, local_files_only=True)


def frame(r):
    """The text the server puts before the answer: system, user, and the empty thought."""
    return tok.apply_chat_template([{"role": "system", "content": r["system"]}, {"role": "user", "content": r["instruction"]}],
                                   tokenize=False, add_generation_prompt=True, enable_thinking=False)


def ids(text):
    return tok(text, add_special_tokens=False)["input_ids"]  # the template already holds <bos>


rows = [json.loads(line) for line in open(o.dpo or o.data, encoding="utf-8")]
random.Random(42).shuffle(rows)
out, long = [], 0
for r in rows:
    p = frame(r)
    if o.dpo:
        n = len(ids(p)) + max(len(ids(r[w])) for w in ("chosen", "rejected")) + 2
        # TRL tokenizes these strings itself: it adds <bos>, and eos_token where a side does not end in it
        item = {"prompt": p.removeprefix(tok.bos_token), "chosen": r["chosen"] + "<turn|>", "rejected": r["rejected"] + "<turn|>", "n": n}
    else:
        pi, ci = ids(p), ids(r["output"] + TURN_END)
        item = {"input_ids": pi + ci, "labels": [-100] * len(pi) + ci, "n": len(pi) + len(ci)}
    if item["n"] > o.max_len:
        long += 1
        continue
    out += [item] * (o.weight if not o.dpo and r.get("meta", {}).get("tier") == "verified" else 1)
if o.memtest:
    out = sorted(out, key=lambda x: -x["n"])[:16]
print(f"{len(rows)} rows, {long} over {o.max_len} tokens left out, {len(out)} to train on, longest {max(x['n'] for x in out)}", flush=True)
data = Dataset.from_list([{k: v for k, v in x.items() if k != "n"} for x in out])  # --weight repeats a row's own dict

model = AutoModelForCausalLM.from_pretrained(
    o.model, device_map={"": 0}, dtype=torch.bfloat16, low_cpu_mem_usage=True, local_files_only=True,
    quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                           bnb_4bit_compute_dtype=torch.bfloat16, bnb_4bit_use_double_quant=True))
model = prepare_model_for_kbit_training(model)
# it turns the embeddings and norms to float32 (1.9 GiB more, and every checkpointed activation twice the size)
for p in model.parameters():
    if p.dtype == torch.float32:
        p.data = p.data.to(torch.bfloat16)
if o.adapter:
    model, lora = PeftModel.from_pretrained(model, o.adapter, is_trainable=True), None
else:
    lora = LoraConfig(r=o.rank, lora_alpha=2 * o.rank, lora_dropout=0.05, task_type="CAUSAL_LM",
                      target_modules=r".*language_model.*\.(q_proj|k_proj|v_proj|o_proj|gate_proj|up_proj|down_proj)")
common = dict(output_dir=o.out, num_train_epochs=o.epochs, per_device_train_batch_size=1, gradient_accumulation_steps=8, torch_empty_cache_steps=1,
              gradient_checkpointing=True, lr_scheduler_type="cosine", bf16=True, logging_steps=1 if o.memtest else 5,
              warmup_steps=0 if o.memtest else max(1, round(0.05 * o.epochs * len(out) / 8)),
              save_strategy="no" if o.memtest else "steps", save_steps=40, save_total_limit=2, report_to="none", optim="adamw_8bit", seed=42,
              dataset_num_proc=None, dataloader_num_workers=0)
if o.memtest:
    common["max_steps"] = 2
if o.dpo:
    from trl import DPOConfig, DPOTrainer
    tok.eos_token = "<turn|>"
    trainer = DPOTrainer(model=model, args=DPOConfig(learning_rate=o.lr or 5e-6, beta=0.1, max_length=o.max_len, precompute_ref_log_probs=True, **common),
                         train_dataset=data, processing_class=tok, peft_config=lora)
else:
    from trl import SFTConfig, SFTTrainer
    trainer = SFTTrainer(model=model, args=SFTConfig(learning_rate=o.lr or 1e-4, packing=False, max_length=None, **common),
                         train_dataset=data, processing_class=tok, peft_config=lora)
torch.cuda.reset_peak_memory_stats()
t = time.time()
trainer.train(resume_from_checkpoint=o.resume or None)
print(f"{time.time() - t:.0f} s; peak GPU memory {torch.cuda.max_memory_allocated() / 2**30:.1f} GiB allocated, "
      f"{torch.cuda.max_memory_reserved() / 2**30:.1f} GiB reserved", flush=True)
if not o.memtest:
    trainer.save_model(o.out)
    print(f"adapter saved to {o.out}")
