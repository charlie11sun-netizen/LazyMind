# ChronoGraph v1.2 — Temporal Knowledge Graph Reasoning (Self-Contained Paper Summary)
Authors: K. Lindholm, M. Okafor, Y. Chen (2026)
Target Audience: Graduate NLP & Graph ML Seminar
Core Problem: Existing temporal graph networks suffer quadratic attention decay over long event horizons.
Architecture: Dual-Clock Attention combining discrete event-step embeddings with continuous time-delta kernels.
Verified Benchmark Results (all source material included here — no external collection required):
- Primary Dataset: ICEWS-18 (plus GDELT-20k generalization check)
- Mean Reciprocal Rank: MRR=0.418
- Hits@1: 32.4%
- Hits@10: 61.7%
- Inference Throughput: 4.2x faster than RE-GCN on single A100 GPU
Key Ablation Takeaways:
- Removing the continuous time-delta kernel drops MRR by 0.039
- Dual-clock gating cuts peak KV/graph memory by 38%
