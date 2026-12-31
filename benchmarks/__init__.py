"""Benchmark harness for the tool-asset precipitation pipeline (Session 1+).

``dataset_v1/generate_dataset.py`` regenerates ``samples.json`` (100 ground
truth samples). ``evaluate.py`` is the one-command evaluation entry point
(dedup recall/FP, retrieval top-3 hit rate, security interception rate).
``baseline_stubs.py`` provides Mock components so Session 1 can run the full
loop before real implementations land in Sessions 2–9.
"""