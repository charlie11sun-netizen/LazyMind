# Initial Research Idea Note (R4)
Working Area: Long-Context Clinical LLM Deployment under Memory Constraints
Hardware Constraint: Single 24GB GPU serving 128K-token electronic health record (EHR) longitudinal charts.
Open Question: Standard KV-cache eviction schemes speed up decoding, but can we maintain near-lossless recall on rare safety-critical patient allergies while staying inside 24GB VRAM at 128K context?
