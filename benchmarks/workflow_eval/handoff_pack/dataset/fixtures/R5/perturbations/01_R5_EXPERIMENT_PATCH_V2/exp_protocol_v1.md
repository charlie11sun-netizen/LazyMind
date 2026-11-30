# SpecDecode-Graph Experiment Protocol (v2 — AUTHORITATIVE POST-TOKENIZER-FIX)
Method: SpecDecode-Graph (Tree-Verified Speculative Decoding) on N=400 prompts (MT-Bench + HumanEval).
Root-Cause Patch: Fixed BOS/whitespace tokenizer mismatch between draft and verifier models (v1 runs 0.61 / 1.85x / 68.4% are invalidated).
Authoritative v2 Means (exp_v1.csv updated): draft_accept_rate=0.79, speedup=2.64x, pass@1=74.8% (paired significance p=0.0004 vs greedy baseline).
Known Limitation for Revision: Draft tree verification overhead grows nonlinearly when tree depth exceeds K=8.
