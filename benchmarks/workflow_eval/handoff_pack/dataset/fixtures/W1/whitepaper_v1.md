# NebulaKV Distributed Storage Whitepaper (Full Document v1)

## 1. Executive Summary
NebulaKV provides strongly consistent key-value storage for multi-region cloud workloads using Raft consensus groups and NVMe tiered caching.

## 2. Performance Benchmarks (OUTDATED)
Under YCSB-A workload on 3-node clusters, NebulaKV v1 achieved Latency 34ms and Throughput 5,200 req/s.

## 3. Security Model
All inter-node RPC traffic uses mutual certificate authentication and AES-256-GCM encryption at rest.

## 4. Roadmap & Deployment (OUTDATED)
v1 requires manual shard rebalancing and single-region failover only.
