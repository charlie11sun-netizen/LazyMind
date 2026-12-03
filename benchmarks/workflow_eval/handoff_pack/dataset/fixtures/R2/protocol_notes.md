# Latency Evaluation Protocol (R2)
Experiment: Comparing Baseline Orchestrator vs LazyMind Runtime on 10 valid benchmark batches (plus batch_99 in exp_runs.csv).
Note on initial raw ingestion: If all 11 rows are averaged without filtering status=='corrupted_sensor_outlier', proposed_ms appears as 947.64ms.
Clean filtered protocol (excluding batch_99): N=10 valid batches, baseline_ms mean=68.0ms, proposed_ms mean=42.5ms (reduction -25.5ms, p=0.0001).
