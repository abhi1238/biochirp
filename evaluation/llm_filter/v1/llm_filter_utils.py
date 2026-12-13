"""LLM-filter evaluation utilities.

Provides everything the disease/drug/gene benchmark notebooks need:

Model registries
  - SLOW_LLMS / SLOW_LLMS_INFO: blocklist of unreliable/too-slow/too-expensive models
  - CLOUD_LLMS / OLLAMA_LLMS / BIO_HF_LLMS: model registry lists
  - MODEL_COSTS: input/output pricing per 1M tokens (USD)
  - PROTECTED_MODELS: Ollama models kept loaded in VRAM between calls

Data helpers
  - build_universe_and_gold: fetch gold synonym sets from OpenTargets
  - parse_llm_list: tolerant 8-stage LLM output parser

Metrics
  - compute_metrics: full confusion matrix: TP/FP/FN/TN + P/R/F1/Spec
  - _prf: lightweight P/R/F1 for pre-normalised sets

Model callers (single term)
  - _ollama_filter_one: direct Ollama /api/chat HTTP caller
  - _hf_bio_filter_one: HuggingFace 4-bit NF4 inference with timeout
  - _cloud_filter_one: cloud LLM caller via llm_gateway

Per-model runners (all terms, called by notebook cells)
  - run_ollama_model: run one Ollama model over all terms
  - run_cloud_model: run one cloud model over all terms
  - run_bio_hf_model: run one HuggingFace bio-LLM over all terms
  - run_per_encoder: run one model against each encoder's candidates
  - run_all_cloud_models: batch runner for all entries in CLOUD_LLMS
  - run_all_ollama_models: batch runner for all entries in OLLAMA_LLMS
  - run_all_bio_hf_models: batch runner for all entries in BIO_HF_LLMS

Semantic pre-filter
  - EmbeddingPrefilter: multi-encoder cosine-similarity candidate narrower
  - precompute_candidates: pre-run the prefilter for all terms and cache results
  - evaluate_encoder_combinations: P/R/F1 for every union-combination of encoders

Ensemble helpers
  - ensemble_for_term: combine per-model predictions (union/intersect/majority)
  - explore_ensembles: evaluate DEFAULT_ENSEMBLES configurations
  - find_best_3model_combos: exhaustive C(N,3) majority-vote ensemble search
  - sweep_ensemble_thresholds: grid-search eligibility thresholds for 3-model ensembles

Notebook analysis & plotting
  - save_artifacts: persist final_candidates and metric_rows to disk
  - show_per_term_table: colour-styled per-(method, term) results table
  - show_aggregate_leaderboard: mean-F1 leaderboard with cost columns
  - show_encoder_cross_analysis: LLM x encoder F1/recall heatmaps
  - plot_f1_heatmap: per-term F1 heatmap (methods x queries)
  - plot_latency_heatmap: per-term latency heatmap (log-scale)
  - plot_pareto: F1 vs latency Pareto scatter
  - show_precision_leaderboard: precision-first top-15 leaderboard
"""

from __future__ import annotations
import ast, asyncio, gc, json, random, re, subprocess, sys, time, urllib.request
from collections import Counter
from pathlib import Path
import numpy as np

import os as _os

# Path bootstrap
# Notebooks run outside the Docker network, so we add every package root that
# the production services use to sys.path at import time.
# this block must run before any local-package imports below.
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent.parent
for _p in [_ROOT/"evaluation",                         # evaluation/, for utility and shared_synonym_utility
           _ROOT/"app/tools/expand_synonyms/app", _ROOT/"app/services/synonyms",
           _ROOT, _ROOT/"app", _ROOT/"config", _ROOT/"app/tools/fuzzy/app",
           _ROOT/"app/tools/llm_member_filter/app", _ROOT/"app/utils"]:
    if str(_p) not in sys.path: sys.path.insert(0, str(_p))



# Local-package imports, must come after the sys.path bootstrap above.
import utility                              # evaluation/utility.py
                                            # (re-exports from evaluation/shared_synonym_utility.py)
from fuzzy import fuzzy_filter_choices_multi_scorer
from llm_gateway import call_llm_sync      # app/utils/llm_gateway.py, single LLM gateway

# Docker to localhost URL rewrite
# When running notebooks on the host, OPENAI_BASE_URL may still point at the
# Docker service name (biochirp_litellm). Replace it with localhost so the
# litellm proxy is reachable from outside the container network.
_b = _os.environ.get("OPENAI_BASE_URL", "")
if "biochirp_litellm" in _b:
    _os.environ["OPENAI_BASE_URL"] = _b.replace("biochirp_litellm", "localhost")
    print(f"[llm_filter_utils] rewrote OPENAI_BASE_URL → {_os.environ['OPENAI_BASE_URL']}")

# Model blocklist
# Maps model label to (mean_latency_s, reason_string).
# Any model in this dict is skipped when skip_slow=True is passed to a runner.
# Add entries here after a bench run shows a model is unreliable or too slow.
SLOW_LLMS_INFO: dict[str, tuple[float, str]] = {
    "qwen3:4b":         (54.4,  "54.4 s mean (57.7/54.3/51.2 s). Thinking-mode floods output."),
    "llama3.2:1b":      (0.0,   "53% zero-F1 on disease bench (1B params — too small for reliable list-format output)."),
    "BioMistral-7B":    (18.6,  "Verified 2026-05-25 (×2 runs): F1=0/3 disease terms. First query 18-20 s (model load), subsequent queries 0.33 s (immediate EOS). Gene bench mean F1=0.200 / drug bench 0.194 are erratic at 47 % / 36 % zero rate — not reliable enough for inclusion."),
    "gpt-oss-20b":           (0.075, "Groq direct $0.30/M out — active in CLOUD_LLMS via Groq; OpenRouter routing was unreliable"),  # openai/gpt-oss-20b 250K TPM
    "gemma-3-12b":      (1.4,   "All 3 trials empty — parse failure."),
    "phi3.5":           (180.0, "Verified 2026-05-25: all 3 queries timed out at 180 s, F1=0/3. Worse than phi3:mini — context window too small for the candidate list."),
    "phi3:mini":        (96.0,  "Verified 2026-05-25: mean 96 s (180 s timeout on Q1, 69 s / 38 s on Q2-Q3). Precision perfect but recall near-zero — context too short to cover full candidate list."),
    "BioGPT":           (0.2,   "Verified 2026-05-25: F1=0/3 terms, mean 0.2 s. GPT-2 decoder — no chat template, no instruction-following capability."),
    "BioMedLM":         (19.8,  "Verified 2026-05-25: F1=0/3 terms, mean 19.8 s. GPT-2-style decoder, not instruction-tuned."),
    "BioMedGPT-LM-7B":  (222.0, "Verified 2026-05-25: F1=0/3 terms, mean 222 s. 7B model but generates no valid list output."),
    "glm-4.5-air":      (69.9,  "69.9 s mean (102.5/58.5/48.6 s). OpenRouter free tier."),
    "nemotron-nano-9b": (44.3,  "44.3 s mean (63.8/42.7/26.6 s). OpenRouter free tier."),
    "gpt-oss-120b-free":(20.7,  "20.7 s mean (30.3/17.4/14.5 s). OpenRouter free tier."),
    "deepseek-v4-free": (26.0,  "~26 s with retries; shared global rate limit on free tier. Use paid deepseek-v4-flash instead."),
    # Paid version exists but cost > $0.20/M out (verified 2026-05-25 / 2026-05-27)
    "trinity-large":    (0.0,   "Paid $0.85/M out — over $0.20 threshold. Disabled."),
    "gemma-4-31b":      (0.0,   "Paid $0.37/M out — over $0.20 threshold. Disabled."),
    "nemotron-super":   (0.0,   "Paid $0.45/M out — over $0.20 threshold. Disabled."),
    "gemma-4-26b":      (0.0,   "Paid $0.33/M out — over $0.20 threshold. Disabled."),
    "gpt":              (0.0,   "openai/gpt-4.1-nano — $0.40/M out. Over $0.20 threshold. Disabled 2026-05-27."),
    "gemini":           (0.0,   "google/gemini-2.5-flash-lite — $0.40/M out. Over $0.20 threshold. Disabled 2026-05-27."),
    "grok":             (0.0,   "x-ai/grok-4 — $2.50/M out on OpenRouter. 12× over threshold. Disabled."),
    # No paid version on OpenRouter, removed entirely
    "laguna-m1":        (137.4, "No paid version on OpenRouter. Was slow (137 s free tier). Removed."),
    "laguna-xs2":       (0.0,   "No paid version on OpenRouter. Removed."),
    "cobuddy":          (151.0, "No paid version on OpenRouter. Was slow (151 s free tier). Removed."),
    "nemotron-omni":    (0.0,   "No paid version on OpenRouter. Removed."),
    "mistral-small-24b":(0.0,   "Consistent 429 from DeepInfra upstream (shared key rate-limited). Re-enable at off-peak or add personal DeepInfra key via openrouter.ai/settings/integrations."),
}

# Fast lookup set, used by _should_skip().
SLOW_LLMS: set[str] = set(SLOW_LLMS_INFO)

# Models that stay loaded in Ollama VRAM between queries (unload_after is ignored for these).
# phi4:14b and qwen2.5-coder:7b are the primary production filter models.
PROTECTED_MODELS: set[str] = {"phi4:14b", "qwen2.5-coder:7b"}

# Model registries
# Used by plot scripts for tier classification and by batch-runner helpers.
# Each tuple: (label, fn_name, extra_kw) for cloud; (label, tag) for Ollama;
# (label, hf_id, is_chat) for HF bio-LLMs.

# All cloud models, includes both native-provider and OpenRouter-routed.
CLOUD_LLMS: list[tuple] = [
    # Fast + cheap (≤ $0.40/M out), verified 2026-05-31 via deep-research
    # Pricing: adversarially confirmed from openrouter.ai + 3+ independent aggregators.
    # provider.order pins routing to budget-verified providers; allow_fallbacks=True for resilience.
    # Ordered by output cost (cheapest first).
    ("nemo-12b",            "return_openrouter_member", {"model": "mistralai/mistral-nemo",
                                                         "extra_body": {"provider": {"order": ["DekaLLM"], "allow_fallbacks": True}}}),                              # $0.03/M out, DekaLLM (Fireworks/Together/Lepton not on OR)
    ("llama-8b",            "return_llama_member",      {"model": "llama-3.1-8b-instant"}),                                                                           # Groq direct $0.08/M out | 250K TPM 1K RPM 131K ctx | fast LPU (OpenRouter unreliable for this model)
    ("qwen2.5-7b",           "return_openrouter_member", {"model": "qwen/qwen-2.5-7b-instruct",
                                                          "extra_body": {"provider": {"order": ["Phala"], "allow_fallbacks": True}}}),                               # $0.10/M out, Phala (Fireworks/DeepInfra not on OR; Together $0.30, rejected)
    ("qwen3-235b",           "return_openrouter_member", {"model": "qwen/qwen3-235b-a22b-2507",
                                                          "extra_body": {"provider": {"order": ["DeepInfra", "Fireworks", "Together"], "allow_fallbacks": True}}}),          # $0.10/M out, Instruct-2507: non-thinking by design; MoE 235B/22B active; 262K ctx
    ("nova-micro",           "return_openrouter_member", {"model": "amazon/nova-micro-v1",
                                                          "extra_body": {"provider": {"order": ["Amazon Bedrock"], "allow_fallbacks": True}}}),                              # $0.14/M out
    ("gpt-oss-20b",          "return_llama_member",      {"model": "openai/gpt-oss-20b"}),                                                                           # Groq direct $0.30/M out | 250K TPM 1K RPM 131K ctx (OpenRouter unreliable for this model)
    ("deepseek-v4-flash",    "return_openrouter_member", {"model": "deepseek/deepseek-v4-flash",
                                                          "extra_body": {"provider": {"order": ["Baidu", "DeepInfra"], "allow_fallbacks": True}}}),                   # $0.197/M out, Baidu $0.197 fp8 1M ctx | DeepInfra $0.20 fp4 (DeepSeek direct $0.28, rejected)
    # $0.40–$0.50/M extended budget (Qwen + Gemma), verified 2026-05-31
    ("gemma-3-12b",          "return_openrouter_member", {"model": "google/gemma-3-12b-it",
                                                          "extra_body": {"provider": {"order": ["DeepInfra", "Fireworks", "Together"], "allow_fallbacks": True}}}),          # $0.13/M out
    ("gemma-3-27b",          "return_openrouter_member", {"model": "google/gemma-3-27b-it",
                                                          "extra_body": {"provider": {"order": ["DeepInfra"], "allow_fallbacks": True}}}),                            # $0.16/M out, DeepInfra sole budget provider (Fireworks/Together not on OR)
    ("qwen3-14b",            "return_openrouter_member", {"model": "qwen/qwen3-14b",
                                                          "extra_body": {"provider": {"order": ["DeepInfra"], "allow_fallbacks": True},
                                                                         "enable_thinking": False}}),                                                                        # $0.24/M out, DeepInfra (Fireworks/Together not on OR; thinking off)
    ("qwen3-32b",            "return_openrouter_member", {"model": "qwen/qwen3-32b",
                                                          "extra_body": {"provider": {"order": ["DeepInfra"], "allow_fallbacks": True},
                                                                         "enable_thinking": False}}),                                                                        # $0.28/M out, DeepInfra (Fireworks/Together not on OR; thinking off)
    ("gemma-4-26b",          "return_openrouter_member", {"model": "google/gemma-4-26b-a4b-it",
                                                          "extra_body": {"provider": {"order": ["Cloudflare", "DekaLLM"], "allow_fallbacks": True}}}),                # $0.33/M out, Cloudflare $0.30 | DekaLLM $0.33 (DeepInfra $0.34, rejected; Fireworks not on OR)
    ("gemma-4-31b",          "return_openrouter_member", {"model": "google/gemma-4-31b-it",
                                                          "extra_body": {"provider": {"order": ["DeepInfra"], "allow_fallbacks": True}}}),                            # $0.37/M out, DeepInfra turbo/fp4 (SiliconFlow not on OR; Parasail $0.40, rejected)
    ("qwen3-8b",             "return_openrouter_member", {"model": "qwen/qwen3-8b",
                                                          "extra_body": {"provider": {"order": ["Fireworks", "Together", "DeepInfra"], "allow_fallbacks": True},
                                                                         "enable_thinking": False}}),                                                                        # $0.40/M out, thinking disabled for speed; 131K ctx
    ("gemini-2.5-flash-lite","return_openrouter_member", {"model": "google/gemini-2.5-flash-lite",
                                                          "extra_body": {"provider": {"order": ["Google AI Studio"], "allow_fallbacks": True}}}),                            # $0.40/M out, reasoning OFF by default; GA Feb 2026
    ("gpt-4.1-nano",         "return_openrouter_member", {"model": "openai/gpt-4.1-nano",
                                                          "extra_body": {"provider": {"order": ["OpenAI"], "allow_fallbacks": True}}}),                                      # $0.40/M out
    # Legacy / benchmark history (do not use in new runs)
    ("llama",            "return_openrouter_member", {"model": "meta-llama/llama-3.1-8b-instruct"}),   # $0.05/M, price-weighted routing (slow)
    # ("gpt-oss-20b",    "return_openrouter_member", {"model": "openai/gpt-oss-20b"}),  # legacy OR, now Groq direct
    ("mistral-small-24b","return_openrouter_member", {"model": "mistralai/mistral-small-24b-instruct-2501"}),
    # disabled, too expensive / too slow / deprecated
    # ("grok",  "return_openrouter_member", {"model": "x-ai/grok-4"}),                            # $2.50/M out
    # ("gemini-2.0-flash-lite","return_openrouter_member", {"model": "google/gemini-2.0-flash-lite-001"}),  # DEPRECATED Jun 1 2026
    # ("gemini-2.0-flash","return_openrouter_member", {"model": "google/gemini-2.0-flash-001"}),  # DEPRECATED Jun 1 2026
    # ("gpt-oss-120b","return_openrouter_member", {"model": "openai/gpt-oss-120b"}),              # ~40s/term
    # ("trinity-large","return_openrouter_member", {"model": "arcee-ai/trinity-large-thinking"}),
    # ("nemotron-super","return_openrouter_member", {"model": "nvidia/nemotron-3-super-120b-a12b"}),
]

# OpenRouter-only subset, (label, extra_kw); used by plot scripts for tier classification.
OPENROUTER_LLMS: list[tuple] = [
    (l, kw) for l, fn, kw in CLOUD_LLMS if fn == "return_openrouter_member"
]

# Per-model pricing (input, output) in USD per 1 million tokens.
# Source: openrouter.ai, verified 2026-05-27.
# Local (Ollama / HF) models have 0.0/0.0, they run on self-hosted GPU.
# Disabled models are included for reference (shown greyed-out in leaderboard).
MODEL_COSTS: dict[str, tuple[float, float]] = {
    # label                    (in $/1M,  out $/1M)   verified source / notes
    # Active recommended (≤ $0.50/M out, verified 2026-05-31)
    "nemo-12b":              (0.020, 0.030),  # mistralai/mistral-nemo
    "llama-groq":            (0.020, 0.050),  # meta-llama/llama-3.1-8b-instruct, Groq
    "llama-8b":              (0.050, 0.080),  # llama-3.1-8b-instant via Groq direct, $0.05in/$0.08out
    "qwen2.5-7b":            (0.040, 0.100),  # qwen/qwen-2.5-7b-instruct, 3-0
    "gemma-3-12b":           (0.040, 0.130),  # google/gemma-3-12b-it, 3-0; DeepInfra cheapest
    "nova-micro":            (0.035, 0.140),  # amazon/nova-micro-v1
    "gemma-3-27b":           (0.080, 0.160),  # google/gemma-3-27b-it, 3-0; DeepInfra $0.08/$0.16
    "deepseek-v4-flash":     (0.098, 0.197),  # deepseek/deepseek-v4-flash, MoE 284B/13B active; live API: $0.0983/$0.1966
    "qwen3-14b":             (0.100, 0.240),  # qwen/qwen3-14b, 3-0; thinking disabled
    "qwen3-32b":             (0.080, 0.280),  # qwen/qwen3-32b, 3-0; thinking disabled
    "gemma-4-26b":           (0.060, 0.330),  # google/gemma-4-26b-a4b-it, MoE; free tier available
    "gemma-4-31b":           (0.120, 0.370),  # google/gemma-4-31b-it, 3-0; DeepInfra/SiliconFlow
    "qwen3-8b":              (0.050, 0.400),  # qwen/qwen3-8b, thinking disabled; 131K ctx
    "gemini-2.5-flash-lite": (0.100, 0.400),  # google/gemini-2.5-flash-lite, reasoning OFF default
    "gpt-4.1-nano":          (0.100, 0.400),  # openai/gpt-4.1-nano
    # Legacy labels (backward compat)
    "llama":                 (0.020, 0.050),  # bare slug, price-weighted routing (slow)
    "gpt":                   (0.100, 0.400),  # legacy label for gpt-4.1-nano
    "gemini":                (0.100, 0.400),  # legacy label for gemini-2.5-flash-lite
    # Benchmark history (not in active runs)
    "mistral-small-24b":     (0.050, 0.080),  # mistralai/mistral-small-24b-instruct-2501
    "qwen3-235b":            (0.071, 0.100),  # qwen/qwen3-235b-a22b-2507, Instruct-2507 non-thinking; MoE 235B/22B active; 262K ctx; 3-0
    "gpt-oss-120b":          (0.039, 0.180),  # openai/gpt-oss-120b, consistently slow
    # disabled / too expensive
    "grok":                  (1.250, 2.500),  # x-ai/grok-4
    "trinity-large":         (0.220, 0.850),  # arcee-ai/trinity-large-thinking
    "nemotron-super":        (0.090, 0.450),  # nvidia/nemotron-3-super-120b-a12b
    # deprecated (shutdown Jun 1 2026), do not use
    "gemini-2.0-flash-lite": (0.075, 0.300),  # google/gemini-2.0-flash-lite-001, DEPRECATED
    "gemini-2.0-flash":      (0.100, 0.400),  # google/gemini-2.0-flash-001, DEPRECATED
}

# Local Ollama models, (label, tag).
OLLAMA_LLMS: list[tuple] = [
    ("phi4:14b",              "phi4:14b"),
    ("qwen2.5-coder:7b",      "qwen2.5-coder:7b"),
    ("qwen3:4b",              "qwen3:4b"),
    ("phi4-mini",             "phi4-mini"),
    ("phi3.5",                "phi3.5"),
    ("phi3:mini",             "phi3:mini"),
    ("llama3.1:8b",           "llama3.1:8b"),
    ("llama3.2:3b",           "llama3.2:3b"),
    ("mistral:7b",            "mistral:7b"),
    ("qwen2.5:3b",            "qwen2.5:3b"),
    ("gemma3:4b",             "gemma3:4b"),
    ("exaone3.5:2.4b",        "exaone3.5:2.4b"),
    ("qwen3:1.7b",            "qwen3:1.7b"),
    ("qwen2.5:1.5b-instruct", "qwen2.5:1.5b-instruct"),
    ("smollm2:1.7b",          "smollm2:1.7b"),
    ("llama3.2:1b",           "llama3.2:1b"),
    ("gemma3:1b",             "gemma3:1b"),
    ("qwen3:0.6b",            "qwen3:0.6b"),
]

# HuggingFace bio-specialist generative LLMs, (label, hf_id, is_chat).
BIO_HF_LLMS: list[tuple] = [
    ("BioMistral-7B",   "BioMistral/BioMistral-7B",             True),
    ("OpenBioLLM-8B",   "aaditya/Llama3-OpenBioLLM-8B",         True),
    ("Meerkat-8B",      "dmis-lab/llama-3-meerkat-8b-v1.0",     True),
    ("Med42-8B",        "m42-health/Llama3-Med42-8B",            True),
    ("Asclepius-8B",    "starmpcc/Asclepius-Llama3-8B",          True),
    ("BioMedGPT-LM-7B", "PharMolix/BioMedGPT-LM-7B",            True),
    ("BioGPT",          "microsoft/biogpt",                      False),
    ("BioMedLM",        "stanford-crfm/BioMedLM",                False),
]

# Six biomedical sentence-transformer encoders used by EmbeddingPrefilter.
# Each has different training objectives; majority-vote across them gives robust recall.
PREFILTER_TRANSFORMERS = [
    "malteos/scincl",                                            # citation-graph contrastive (cross-domain)
    "pritamdeka/S-PubMedBERT-MS-MARCO",                         # question to passage retrieval (MS-MARCO fine-tune)
    "nuvocare/WikiMedical_sent_biobert",                         # Wikipedia medical sentences
    "NeuML/pubmedbert-base-embeddings",                          # PubMed abstract embeddings, ST-native
    "cambridgeltl/SapBERT-from-PubMedBERT-fulltext-mean-token", # UMLS synonym pairs, mean-token pooling
    "FremyCompany/BioLORD-2023",                                 # ontology-grounded biomedical concept embeddings (UMLS/SNOMED-linked)
]

# System prompt loaded from disk; shared by every LLM caller in this file.
PROMPT_MD = (_ROOT / "resources" / "prompts" / "semantic_match_agent.md").read_text()


# String normalisation helpers

def normalize(s: str) -> str:
    """Return a lowercase, whitespace-stripped string.

    Args:
        s (str): Any value; non-strings are coerced to an empty string.

    Returns:
        ``s.strip().lower()`` for strings; ``""`` for all other types.
    """
    return s.strip().lower() if isinstance(s, str) else ""

def _norm_set(items) -> set[str]:
    """Coerce a string, list, or set to a set of non-empty normalised strings.

    Args:
        items (str | Iterable[str] | None): A single string, or any iterable of strings (list, set, tuple).
               ``None`` and empty collections produce an empty set.

    Returns:
        Set of ``normalize(x)`` values, with empty strings excluded.
    """
    if isinstance(items, str):
        item_list = [items]
    else:
        item_list = items or []
    result = set()
    for x in item_list:
        n = normalize(x)
        if n:
            result.add(n)
    return result


# LLM output parser

def parse_llm_list(raw: str) -> list[str]:
    """Tolerant 8-stage parser that extracts a string list from any LLM output format.

    Handles: <think> blocks, markdown fences, JSON arrays, Python literals,
    unquoted bracket lists, bullet/numbered lines, prose-with-colon, and plain
    newline-separated text. Matches the production parser in expand_and_match_db
    plus two additional fallback stages.

    Args:
        raw (str): Raw text returned by an LLM (may contain thinking blocks, fences,
             inconsistent quoting, or prose around the list).

    Returns:
        List of extracted string items.  Returns ``[]`` on empty / unparseable input.
    """
    if not raw:
        return []

    # Stage 1, strip chain-of-thought blocks (DeepSeek-R1, QwQ, Grok reasoning)
    text = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()

    # Stage 2, strip markdown code fences (```json ... ``` or ```python ... ```)
    fenced = re.sub(r"^```(?:json|python)?\s*", "", text, flags=re.IGNORECASE)
    fenced = re.sub(r"\s*```$", "", fenced, flags=re.IGNORECASE).strip()

    # Stage 3, isolate the first [...] span; avoids trailing prose contamination
    arr_m = re.search(r"\[[\s\S]*?\]", fenced)
    if arr_m:
        cleaned = arr_m.group(0)
    else:
        cleaned = fenced

    # Stage 4, JSON / Python literal: the happy path for well-behaved models
    for parser in (json.loads, ast.literal_eval):
        try:
            v = parser(cleaned)
            if isinstance(v, (list, tuple, set)):
                # Unwrap [[...]] double-nesting that some models emit
                if len(v) == 1 and isinstance(v[0], list):
                    items = list(v[0])
                else:
                    items = list(v)
                # Strip wrapping single quotes that some models (e.g. qwen2.5-7b) emit:
                # ["'SLC2A1'", "'BRCA1'"] to ["SLC2A1", "BRCA1"]
                # Only strip when quotes wrap the ENTIRE item (both ends), avoids
                # corrupting sequences like "5'-ATCG-3'" that have internal quotes.
                # _validate_kept does case-insensitive exact match so "'SLC2A1'" ≠ "SLC2A1".
                return [
                    x[1:-1] if len(x) >= 2 and x[0] == "'" and x[-1] == "'" else x
                    for x in items if isinstance(x, str)
                ]
        except Exception:
            pass

    # Stage 5, bracket regex: handles unquoted items like [foo, bar] that literal_eval rejects
    br_m = re.match(r"^\s*\[(.+)\]\s*$", cleaned, re.DOTALL)
    if br_m:
        parts = []
        for s in br_m.group(1).split(","):
            s = s.strip().strip("'\"")
            if s:
                parts.append(s)
        if parts:
            return parts

    # Stage 6, bullet / numbered list lines: "- item", "* item", "- item", "1. item"
    bullets = re.findall(r"^[ \t]*(?:\d+\.|[-*•])\s+(.+?)$", text, re.MULTILINE)
    if bullets:
        return [b.strip().strip("'\"") for b in bullets]

    # Stage 7, prose-with-colon: "The matching items are: foo, bar, baz"
    # Require ≥2 comma-separated parts to avoid false triggers on single-item sentences.
    colon_m = re.search(r":\s*(.+)$", text, re.MULTILINE)
    if colon_m:
        parts = [x.strip().strip("'\"") for x in colon_m.group(1).split(",") if x.strip()]
        if len(parts) >= 2:
            return parts

    # Stage 8, newline-split last resort (mirrors production safe_parse_list)
    lines = []
    for ln in text.splitlines():
        if not ln.strip():
            continue
        clean = re.sub(r"^(?:\d+\.|[-*•])\s*", "", ln).strip().strip("'\"")
        if clean:
            lines.append(clean)
    return lines


# Metric helpers

def compute_metrics(gt, pred, universe: set[str]) -> dict:
    """Return full confusion-matrix metrics for a single (gold, predicted) pair.

    Both inputs are normalised and intersected with *universe* before comparison,
    so items outside the candidate pool and case variations are ignored.

    Args:
        gt (set[str] | list[str]): Ground-truth synonym set (strings or iterables of strings).
        pred (set[str] | list[str]): Predicted synonym set returned by a filter model.
        universe (set[str]): Normalised set of all candidate strings for this term
                  (used to compute TN and specificity).

    Returns:
        Dict with keys: ``tp``, ``fp``, ``fn``, ``tn`` (int counts),
        ``precision``, ``recall``, ``f1``, ``specificity`` (float 0–1).
    """
    G = _norm_set(gt) & universe
    P = _norm_set(pred) & universe

    tp = len(G & P)
    fp = len(P - G)
    fn = len(G - P)
    tn = len(universe - (G | P))

    p = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    r = tp / (tp + fn) if (tp + fn) > 0 else 0.0

    if (p + r) > 0:
        f1 = 2 * p * r / (p + r)
    else:
        f1 = 0.0

    if (tn + fp) > 0:
        specificity = tn / (tn + fp)
    else:
        specificity = 0.0

    return {
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": p, "recall": r,
        "f1": f1, "specificity": specificity,
    }

def _prf(gold_n: set, cands_n: set) -> tuple[float, float, float]:
    """Lightweight (precision, recall, F1) for already-normalised string sets.

    Skips normalisation and TN/specificity to minimise per-call overhead.
    Used inside tight inner loops (evaluate_encoders, evaluate_encoder_combinations)
    where only P/R/F1 are needed and the sets are pre-normalised.

    Args:
        gold_n (set[str]): Normalised gold-synonym set (already intersected with universe).
        cands_n (set[str]): Normalised candidate set produced by an encoder or model.

    Returns:
        Tuple ``(precision, recall, f1)`` as floats in [0, 1].
        Returns ``(0., 0., 0.)`` when both sets are empty.
    """
    tp = len(gold_n & cands_n)
    r  = tp / len(gold_n)  if gold_n  else 0.
    p  = tp / len(cands_n) if cands_n else 0.
    if (p + r) > 0:
        f1 = 2 * p * r / (p + r)
    else:
        f1 = 0.0
    return p, r, f1

def _validate_kept(kept: list, candidates: list) -> list:
    """Filter LLM-returned items to only those present in the original candidate list.

    Prevents false positives caused by the model hallucinating strings that were
    never in the input list.  Comparison is case-insensitive; returned items use
    the casing from *candidates* (not the model output).

    Args:
        kept (list[str]): List of strings returned by the LLM as its answer.
        candidates (list[str]): Original candidate list that was sent to the LLM.

    Returns:
        Subset of *kept* that matches an entry in *candidates* (original casing).
    """
    # Build a lowercase to original-case lookup for fast membership check
    lookup = {}
    for c in candidates:
        lookup[c.lower()] = c

    result = []
    for k in kept:
        if isinstance(k, str) and k.lower() in lookup:
            result.append(lookup[k.lower()])
    return result

def _auto_device() -> str:
    """Detect the best available torch device.

    Returns:
        ``"cuda:0"`` when a CUDA GPU is available; ``"cpu"`` otherwise.
    """
    import torch
    return "cuda:0" if torch.cuda.is_available() else "cpu"

def _should_skip(label: str, skip_slow: bool, verbose: bool) -> bool:
    """Check whether a model should be skipped due to the SLOW_LLMS blocklist.

    Args:
        label (str): Model label (key in SLOW_LLMS_INFO / SLOW_LLMS).
        skip_slow (bool): When ``False`` the function always returns ``False``,
                   even if the model is blocklisted.
        verbose (bool): Print the skip reason and recorded latency when ``True``.

    Returns:
        ``True`` if ``skip_slow=True`` and *label* is in SLOW_LLMS; ``False`` otherwise.
    """
    if not (skip_slow and label in SLOW_LLMS):
        return False
    if verbose:
        n = SLOW_LLMS_INFO.get(label)
        print(f"[{label}] SKIPPED{f' ({n[0]:.1f}s: {n[1]})' if n else ''}")
    return True


# Result accumulation

def _record(fc, rows, univ, term, label, kept, lat, pn=None, verbose=True):
    """Compute metrics for one (term, model) pair and store the result.

    Args:
        fc (dict): ``final_candidates`` dict mutated in place.
                 Shape: ``{term: {"ground_truth": set, <label>: set, "latency": {}}}``.
        rows (list[dict]): Flat list of metric dicts, one per *(term, label)* pair.
                 Mutated in place.
        univ (set[str]): Normalised universe set used by ``compute_metrics`` for TN/specificity.
        term (str): Query entity string (e.g. ``"Asthma"``).
        label (str): Model label used as the ``method`` key (e.g. ``"phi4:14b"``).
        kept (set[str] | list[str]): Set (or list) of items kept by the model for this term.
        lat (float): Wall-clock latency in seconds for this model call.
        pn (int | None): Number of candidates used for this term when ``candidates_dict``
                 was provided; ``None`` when the full universe was used.
        verbose (bool): Print a one-line P/R/F1 summary to stdout when ``True``.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    if term not in fc:
        fc[term] = {"ground_truth": set(), "latency": {}}

    # Store what the model kept
    fc[term][label] = set(kept)
    fc[term]["latency"][label] = lat

    # Compute metrics and append a result row
    m = compute_metrics(fc[term]["ground_truth"], kept, univ)
    row = {"query": term, "method": label, **m, "latency": lat}
    if pn is not None:
        row["prefilter_size"] = pn
    rows.append(row)

    if verbose:
        lat_s = f"{lat:.2f}s" if lat is not None else "N/A"
        print(f"  [{term:<32}] P={m['precision']:.3f} R={m['recall']:.3f} F1={m['f1']:.3f} "
              f"Spec={m['specificity']:.3f} | {lat_s}{f' pn={pn}' if pn else ''}")




# Ollama (direct HTTP) helpers
# The eval notebooks run on the host, not inside Docker, so we resolve the
# container's bridge IP via docker inspect rather than using the service hostname.

def _ollama_base_url(container="biochirp_ollama") -> str:
    """Resolve the HTTP base URL of an Ollama container via docker inspect.

    Args:
        container (str): Docker container name (default ``"biochirp_ollama"``).

    Returns:
        ``"http://<bridge-ip>:11434"`` for the container's first bridge network IP.

    Raises:
        subprocess.CalledProcessError: If ``docker inspect`` fails (container not running).
    """
    ip = subprocess.check_output(
        ["docker", "inspect", container, "--format",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"],
        text=True).strip().split()[0]
    return f"http://{ip}:11434"

def _ollama_filter_one(base, tag, category, term, candidates, timeout=180.) -> tuple:
    """POST one /api/chat request to Ollama and return validated kept items.

    Uses the native Ollama ``/api/chat`` endpoint rather than the OpenAI-compat
    ``/v1`` path so that ``think=False`` can be passed directly for Qwen3 models.

    ``num_ctx=8192`` matches the production litellm_config.yaml for phi4:14b and
    qwen2.5-coder:7b (saves ~10 GB VRAM vs the 16384 default).

    Args:
        base (str): Base URL of the Ollama container, e.g. ``"http://172.17.0.2:11434"``.
        tag (str): Ollama model tag, e.g. ``"phi4:14b"``.
        category (str): Category label forwarded verbatim in the user prompt.
        term (str): Query entity string (e.g. ``"Asthma"``).
        candidates (list[str]): List of candidate strings the model must filter.
        timeout (float): HTTP request timeout in seconds (default 180 s; first call in
                    ``run_ollama_model`` uses 180 s, subsequent calls use 60 s).

    Returns:
        Tuple ``(kept, latency_s)`` where *kept* is a validated list of strings
        from *candidates* and *latency_s* is wall-clock time. Returns ``([], elapsed)``
        on any error or timeout.
    """
    msg = [
        {"role": "system", "content": PROMPT_MD},
        {"role": "user",   "content": f"Category: {category}, Term: {term}, List of Strings: {candidates}"},
    ]

    payload = {
        "model": tag, "stream": False, "messages": msg,
        "options": {"temperature": 0, "seed": 1, "num_predict": 1200, "num_ctx": 8192},
        "keep_alive": -1,   # -1 = keep loaded indefinitely; prevents mid-benchmark auto-unload
    }
    # Qwen3 models enable thinking mode by default; disable it and allow a longer
    # output budget because the candidate list is large.
    if tag.startswith("qwen3:"):
        payload["think"] = False
        payload["options"]["num_predict"] = 4000
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(
            f"{base}/api/chat",
            json.dumps(payload).encode(),
            {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = (json.loads(r.read()).get("message", {}).get("content") or "").strip()
        kept = _validate_kept(parse_llm_list(raw), candidates)
        if not kept:
            print(f"  [empty-raw/{tag}] {raw[:200]!r}")
        return kept, time.perf_counter() - t0
    except Exception as e:
        print(f"  [Ollama {tag}] {e}")
        return [], time.perf_counter() - t0

def _ollama_unload(tag, container="biochirp_ollama"):
    """Evict a model from Ollama VRAM by running ``ollama stop`` inside the container.

    Silently swallows all errors so a failed unload never aborts a benchmark run.

    Args:
        tag (str): Ollama model tag to unload (e.g. ``"phi4:14b"``).
        container (str): Docker container name (default ``"biochirp_ollama"``).

    Returns:
        None: nothing; it asks Ollama to stop the model.
    """
    try:
        subprocess.run(["docker", "exec", container, "ollama", "stop", tag],
                       check=False, capture_output=True, timeout=10)
    except Exception:
        pass

def clear_ollama_gpu(containers=("biochirp_ollama", "biochirp_ollama_light")) -> None:
    """Unload every resident model from all Ollama containers to fully clear GPU VRAM.

    Runs ``ollama ps`` in each container, then ``ollama stop <tag>`` for every
    loaded model. Silently skips containers that are not running.

    Args:
        containers (Iterable[str]): Iterable of Docker container names to clear
                    (default: both ``biochirp_ollama`` and ``biochirp_ollama_light``).

    Returns:
        None: nothing; it stops every loaded Ollama model.
    """
    for container in containers:
        try:
            ps = subprocess.check_output(
                ["docker", "exec", container, "ollama", "ps"],
                text=True, timeout=10)
            tags = [line.split()[0] for line in ps.splitlines()[1:] if line.strip()]
        except Exception:
            continue
        for tag in tags:
            subprocess.run(["docker", "exec", container, "ollama", "stop", tag],
                           check=False, capture_output=True, timeout=15)
        if tags:
            print(f"  [clear_gpu] {container}: unloaded {', '.join(tags)}")

def warmup_ollama(tags=None, container="biochirp_ollama") -> None:
    """Pre-load Ollama models into VRAM before a benchmark run.

    Sends a 3-token warm-up request per model with ``num_ctx=8192`` and
    ``keep_alive=-1`` so the model stays resident until explicitly unloaded.
    Eliminates the 30–90 s cold-load penalty on the first real query.

    Args:
        tags (Iterable[str] | None): Iterable of Ollama model tags to warm up.
                   Defaults to ``PROTECTED_MODELS`` (phi4:14b, qwen2.5-coder:7b).
        container (str): Docker container name (default ``"biochirp_ollama"``).

    Returns:
        None: nothing; it loads the models into VRAM.
    """
    if tags is None:
        tags = sorted(PROTECTED_MODELS)
    base = _ollama_base_url(container)
    for tag in tags:
        t0 = time.perf_counter()
        print(f"  [warmup] loading {tag} (num_ctx=8192) ... ", end="", flush=True)
        try:
            payload = {
                "model": tag, "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
                "options": {"temperature": 0, "seed": 1, "num_predict": 3, "num_ctx": 8192},
                "keep_alive": -1,
            }
            req = urllib.request.Request(
                f"{base}/api/chat",
                json.dumps(payload).encode(),
                {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                json.loads(r.read())
            print(f"done ({time.perf_counter()-t0:.1f}s)")
        except Exception as e:
            print(f"FAILED: {e}")



# HuggingFace bio-LLM inference

# Process-level model cache: (hf_id, device) to (tokenizer, model).
# Kept alive across terms to amortise the large load cost of 7-8B models.
_HF_BIO_CACHE: dict[tuple, tuple] = {}

# Tracks which (hf_id, device) pairs have already completed ≥1 successful inference.
# Used to switch from the 180 s first-query budget to the 30 s subsequent budget.
_HF_FIRST_DONE: set = set()

def free_hf_bio_cache():
    """Evict all cached HuggingFace bio models and reclaim GPU memory.

    Clears ``_HF_BIO_CACHE`` and ``_HF_FIRST_DONE``, calls ``gc.collect()``,
    and empties the CUDA cache. Call between model families to avoid OOM when
    loading the next 7–8B checkpoint.

    Returns:
        None: nothing; it clears the caches and frees GPU memory.
    """
    import torch
    _HF_BIO_CACHE.clear()
    _HF_FIRST_DONE.clear()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

def _load_hf_model(hf_id, device):
    """Load a HuggingFace model + tokenizer in 4-bit NF4 quantisation, with caching.

    Returns the cached copy immediately if ``(hf_id, device)`` is already in
    ``_HF_BIO_CACHE``; otherwise downloads, quantises, and caches it.
    4-bit NF4 via BitsAndBytes fits 7–8B models in ~4 GB VRAM.

    Args:
        hf_id (str): HuggingFace model identifier (e.g. ``"aaditya/Llama3-OpenBioLLM-8B"``).
        device (str): Torch device string (e.g. ``"cuda:0"`` or ``"cpu"``).

    Returns:
        Tuple ``(tokenizer, model)``: both already moved to *device*.
    """


    if (hf_id, device) in _HF_BIO_CACHE:
        return _HF_BIO_CACHE[(hf_id, device)]
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    tok = AutoTokenizer.from_pretrained(hf_id, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token   # required for batch generation
    # 4-bit NF4 with float16 compute: ~4 GB for a 7B model
    bnb = BitsAndBytesConfig(
        load_in_4bit=True, bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.float16, bnb_4bit_use_double_quant=True)
    mdl = AutoModelForCausalLM.from_pretrained(
        hf_id, trust_remote_code=True,
        quantization_config=bnb, device_map={"": device}).eval()
    _HF_BIO_CACHE[(hf_id, device)] = (tok, mdl)
    return tok, mdl

def _hf_bio_filter_one(label, hf_id, is_chat, category, term, candidates, device) -> tuple:
    """Run one HuggingFace model inference with an adaptive wall-clock timeout.

    Timeout budget:
        - First query per ``(hf_id, device)`` pair: 180 s (model download + 4-bit load + generation).
        - Subsequent queries: 30 s (generation only; model already resident in VRAM).

    Generation runs in a background ``ThreadPoolExecutor`` thread so the timeout
    enforced by ``Future.result(timeout=...)`` does not block the notebook main thread.

    Args:
        label (str): Display label used only for error messages.
        hf_id (str): HuggingFace model ID (e.g. ``"aaditya/Llama3-OpenBioLLM-8B"``).
        is_chat (bool): ``True`` if the model supports a chat template; ``False`` for
                    plain causal-LM generation.
        category (str): Category label forwarded in the system/user prompt.
        term (str): Query entity string (e.g. ``"Asthma"``).
        candidates (list[str]): Candidate strings to filter.
        device (str): Torch device string (e.g. ``"cuda:0"``).

    Returns:
        Tuple ``(kept, latency_s)``.  *kept* is a validated subset of *candidates*.
        Returns ``([], elapsed)`` on timeout or error.
    """
    import torch, concurrent.futures
    key = (hf_id, device)
    is_first = key not in _HF_FIRST_DONE
    timeout = 180. if is_first else 30.
    t_wall = time.perf_counter()

    def _generate():
        """Run the model generation (executed in the timeout thread).

        Returns:
            tuple[list[str], float]: the validated kept items and the generation time in seconds.
        """
        user_msg = f"Category: {category}, Term: {term}, List of Strings: {candidates}"
        tok, mdl = _load_hf_model(hf_id, device)

        # Build prompt using the model's chat template when available
        if is_chat and getattr(tok, "chat_template", None):
            try:
                prompt = tok.apply_chat_template(
                    [{"role": "system", "content": PROMPT_MD},
                     {"role": "user",   "content": user_msg}],
                    tokenize=False, add_generation_prompt=True)
            except Exception:
                # Some templates don't support a separate system role
                prompt = tok.apply_chat_template(
                    [{"role": "user", "content": f"{PROMPT_MD}\n\n{user_msg}"}],
                    tokenize=False, add_generation_prompt=True)
        else:
            prompt = f"{PROMPT_MD}\n\n{user_msg}\n\nOutput (Python list of matching items only):\n"

        max_new = 600
        # Truncate input so input + output fits within the model's context window
        inputs = tok(prompt, return_tensors="pt", truncation=True,
                     max_length=getattr(mdl.config, "max_position_embeddings", 2048) - max_new - 8
                     ).to(device)
        t0 = time.perf_counter()
        try:
            with torch.inference_mode():
                out = mdl.generate(**inputs, max_new_tokens=max_new,
                                   do_sample=False, pad_token_id=tok.pad_token_id)
            # Decode only the newly generated tokens (skip the prompt prefix)
            raw = tok.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True).strip()
        except Exception as e:
            print(f"  [HF {label}] {e}")
            raw = ""
        return _validate_kept(parse_llm_list(raw), candidates), time.perf_counter() - t0

    # Run generation in a separate thread so we can enforce a hard wall-clock timeout
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(_generate)
    try:
        kept, lat = fut.result(timeout=timeout)
        _HF_FIRST_DONE.add(key)   # mark model as warmed up for the 30 s budget
        ex.shutdown(wait=False)
        return kept, lat
    except concurrent.futures.TimeoutError:
        wall = time.perf_counter() - t_wall
        kind = "load+gen (first query)" if is_first else "generation"
        print(f"  [HF {label}] TIMEOUT {wall:.0f}s > {timeout:.0f}s ({kind})")
        ex.shutdown(wait=False)
        return [], wall


# Cloud LLM caller (via llm_gateway)

def _strip_think(text: str) -> str:
    """Remove ``<think>…</think>`` chain-of-thought blocks from a model response.

    Scope: handles only explicitly tagged blocks (DeepSeek-R1, Qwen3, Grok reasoning
    mode).  Untagged reasoning prose is intentionally left for ``parse_llm_list`` to
    handle: its Stage 3 ``[...]`` extractor and Stage 7 prose-with-colon fallback
    recover the answer list even when reasoning text surrounds it.

    Called on the raw gateway answer so the caller can distinguish
    *think-stripped* (model reasoned but returned an empty list) from
    *empty* (model returned nothing at all).

    Args:
        text (str): Raw model response string, possibly containing ``<think>…</think>`` spans.

    Returns:
        Response with all tagged ``<think>`` blocks removed and outer whitespace stripped.
        Untagged content is returned unchanged.
    """
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

# Maps the fn_name strings that notebooks pass to run_cloud_model to gateway provider names.
# Notebooks use the legacy string names; _cloud_filter_one translates them here.
_FN_TO_PROVIDER: dict[str, str] = {
    "return_openrouter_member": "openrouter",
    "return_grok_member":       "grok",
    "return_llama_member":      "groq",
    "return_openai_member":     "openai",
}

def _cloud_filter_one(fn_name, category, term, candidates, **kw) -> tuple:
    """Call one cloud LLM via ``llm_gateway`` and return validated kept items.

    Routes to the correct provider by looking up *fn_name* in ``_FN_TO_PROVIDER``.
    Falls back to calling the function by name from the ``utility`` module for
    legacy fn_name strings not yet in the map.

    Args:
        fn_name (str): Provider key string, e.g. ``"return_openrouter_member"``.
        category (str): Category label forwarded in the user prompt.
        term (str): Query entity string (e.g. ``"Asthma"``).
        candidates (list[str]): Candidate strings passed to the LLM for filtering.
        **kw (Any): Must include ``model="<model_slug>"`` for gateway-routed calls.
                    May include ``extra_body={"provider": {"order": [...]}}`` for
                    OpenRouter provider pinning: ensures cost/throughput control.
                    May include ``seed=<int>`` (default 42) for reproducibility.

    Returns:
        Tuple ``(kept, latency_s, meta)``.
        *kept* is a validated subset of *candidates*.
        *meta* is a dict with keys:
            routed_model  : model string OpenRouter actually resolved to
            input_tokens  : prompt token count (0 if provider does not report)
            output_tokens : completion token count (0 if provider does not report)
        Returns ``([], elapsed, {"routed_model":"","input_tokens":0,"output_tokens":0})``
        on any API or parse error.
    """
    _EMPTY_META: dict = {"routed_model": "", "input_tokens": 0, "output_tokens": 0}
    user_prompt = f"Category: {category}, Term: {term}, List of Strings: {candidates}"

    t0 = time.perf_counter()
    try:
        provider = _FN_TO_PROVIDER.get(fn_name)
        if provider:
            model      = kw.get("model", "")
            extra_body = kw.get("extra_body")          # e.g. {"provider": {"order": ["Groq"]}}
            seed       = kw.get("seed", 42)            # fixed seed to deterministic across re-runs
            # cache_control structured content was reverted, it is Anthropic-only.
            # All other providers (DeepInfra, DekaLLM, Phala, AtlasCloud, Baidu, Cloudflare...)
            # reject or silently ignore the array-format content block, causing retries and
            # verbose fallback outputs that 3× cost and 3× latency. Use plain system= string.
            resp = call_llm_sync(
                model,
                [{"role": "user", "content": user_prompt}],
                provider=provider, system=PROMPT_MD, temperature=0, max_tokens=1024,
                seed=seed, extra_body=extra_body)
            meta = {
                "routed_model":  resp.get("routed_model") or resp.get("model", ""),
                "input_tokens":  resp.get("input_tokens",  0),
                "output_tokens": resp.get("output_tokens", 0),
            }
        else:
            # Legacy path: look up the function in utility or this module by name
            fn = getattr(utility, fn_name, None) or getattr(sys.modules[__name__], fn_name)
            resp = fn(user_prompt=user_prompt, system_prompt=PROMPT_MD, **kw)
            if asyncio.iscoroutine(resp):
                resp = asyncio.run(resp)
            meta = {
                "routed_model":  resp.get("routed_model") or resp.get("model", ""),
                "input_tokens":  resp.get("input_tokens",  0),
                "output_tokens": resp.get("output_tokens", 0),
            }
        _model_id = kw.get("model", "?")
        raw_response = resp["answer"]                    # full text before think-stripping
        answer       = _strip_think(raw_response)        # text after stripping <think> blocks
        kept = _validate_kept(parse_llm_list(answer), candidates)
        if not kept:
            tag = "think-stripped" if raw_response != answer else "empty"
            meta["warning"] = {
                "tag":     "parse_fail",
                "message": f"[empty-raw/{_model_id}|{tag}] {answer[:200]!r}",
            }
        meta["raw_answer"] = answer          # post-strip text (what was parsed)
        meta["raw_response"] = raw_response  # pre-strip text (full model output)
        return kept, time.perf_counter() - t0, meta
    except Exception as e:
        _model_id = kw.get("model", "?")
        err_meta = dict(_EMPTY_META)
        err_meta["warning"] = {
            "tag":     "api_error",
            "message": f"[cloud {_model_id}] {e}",
        }
        return [], time.perf_counter() - t0, err_meta


# # BioChirp baseline filters

# def bc_fuzzy_eq(term, candidates, category, fuzzy_cutoff=90) -> tuple:
#     """BioChirp production fuzzy-match baseline filter.

#     Stage 1: RapidFuzz multi-scorer retains candidates above *fuzzy_cutoff*.
#     Stage 2: The production ``llm_member_filter`` validates the survivors.

#     Args:
#         term:         Query entity string (e.g. ``"Asthma"``).
#         candidates:   List of candidate strings to filter.
#         category:     Category label forwarded to ``llm_member_filter``.
#         fuzzy_cutoff: RapidFuzz minimum score threshold (0–100, default 90).

#     Returns:
#         Tuple ``(kept_set, latency_s)`` where *kept_set* is a ``set`` of matching strings.
#     """
#     t0 = time.perf_counter()
#     try:
#         raw = fuzzy_filter_choices_multi_scorer(queries=term, choices=candidates, min_score=fuzzy_cutoff)
#         kept = set(utility.llm_member_filter(category=category, single_term=term,
#                                              string_list=sorted(raw))) if raw else set()
#     except Exception as e:
#         print(f"  [BC-FuzzyEq] {e}")
#         kept = set()
#     return kept, time.perf_counter() - t0

# def bc_curated(term, category, kind) -> tuple:
#     """BioChirp curated synonym expansion baseline.

#     Calls the production ``expand_synonyms`` service and returns the synonym set
#     for the specified category without any LLM filtering step.

#     Args:
#         term:     Query entity string (e.g. ``"Asthma"``).
#         category: Category key used to extract the synonym list from the service response.
#         kind:     Entity type, one of ``"disease"``, ``"drug"``, or ``"gene"``.

#     Returns:
#         Tuple ``(kept_set, latency_s)`` where *kept_set* is a ``set`` of synonym strings.
#     """
#     t0 = time.perf_counter()
#     kw = {"disease": {"disease_names": [term]},
#           "drug":    {"drug_names":    [term]},
#           "gene":    {"gene_names":    [term]}}.get(kind, {})
#     try:
#         resp = utility.expand_synonyms(**kw, database=None)
#         kept = set(((resp or {}).get("value", {}) or {}).get(category, []) or [])
#     except Exception as e:
#         print(f"  [BC-Curated] {e}")
#         kept = set()
#     return kept, time.perf_counter() - t0


# Gold synonym construction

def build_universe_and_gold(entity_list: list[str], kind: str, seed: int = 1) -> tuple:
    """Fetch gold synonym sets from OpenTargets and build the evaluation universe.

    For each entity, calls the appropriate OpenTargets getter with up to 3 retries,
    deduplicates the results (case-insensitive, output normalised to sentence-case),
    and merges them into a shuffled combined list.

    Args:
        entity_list (list[str]): Disease/drug/gene names to look up.
        kind (str): One of ``"disease"``, ``"drug"``, or ``"gene"``.
        seed (int): Random seed for the universe shuffle (fixed for reproducibility).

    Returns:
        Tuple ``(combined, kv, failed)`` where:

        - *combined*: shuffled list of all unique synonyms across all entities.
        - *kv*: ``{entity: set_of_gold_synonyms}`` ground-truth mapping.
        - *failed*: entities for which the getter returned nothing after 3 retries.
    """
    
    if kind == "disease":
        getter = utility.get_disease_and_descendant_synonyms
    elif kind == "drug":
        getter = utility.get_drug_info
    elif kind == "gene":
        getter = utility.get_synonyms_by_symbol
    else:
        raise ValueError(f"Unknown kind: {kind!r}. Must be 'disease', 'drug', or 'gene'.")

    def _fetch(entity):
        """Call the getter up to 3 times and collect the synonym strings.

        Args:
            entity (str): the entity name to look up.

        Returns:
            set[str] | None: the synonym strings, or None if every attempt failed.
        """
        for _ in range(3):
            try:
                info = getter(entity)
                c = info.get("combined") if isinstance(info, dict) else None
                if isinstance(c, (list, tuple, set)):
                    synonyms = set()
                    for x in c:
                        s = str(x).strip()
                        if s:
                            synonyms.add(s)
                    return synonyms
            except Exception:
                pass
        return None

    def _dedup(terms):
        """Remove case-duplicates; the output is normalised to sentence case (first character upper, rest lower).

        Args:
            terms (Iterable[str]): the synonym strings.

        Returns:
            list[str]: the de-duplicated, normalised strings.
        """
        seen, out = set(), []
        for t in terms:
            if t.strip().lower() in seen:
                continue
            seen.add(t.strip().lower())
            s = t.strip()
            if s:
                out.append(s[0].upper() + s[1:].lower())
            else:
                out.append(s)
        return out

    rng = random.Random(seed)
    combined_set: set[str] = set()
    kv: dict = {}
    failed = []
    for entity in entity_list:
        print(f"Currently running for : {entity}")
        gold = _fetch(entity)
        if gold is None:
            failed.append(entity)
            print("  [WARN] no gold")
            continue
        gold = set(_dedup(gold))
        kv[entity] = gold
        print(f"  gold size: {len(gold)}")
        combined_set |= gold
    # Sort first for determinism, then shuffle with the fixed seed
    combined = sorted(combined_set)
    rng.shuffle(combined)
    return combined, kv, failed


# Embedding pre-filter

class EmbeddingPrefilter:
    """Semantic pre-filter that narrows the candidate universe before LLM calls.

    It encodes the full candidate list once with up to 6 biomedical transformers, then for each query term returns the subset whose
    cosine similarity exceeds a data-adaptive knee threshold. The per-encoder hit sets are combined by the chosen strategy
    ("majority", "union" or "intersect").
    """
    def __init__(self, combined_list, model_names=None, device=None,
                 strategy="majority", top_k=100, min_votes=2, S=2):
        """Store the settings of the pre-filter; the encoders are loaded later by warm_up().

        Args:
            combined_list (list[str]): full universe of candidate strings (encoded at warm-up).
            model_names (list[str] | None): SentenceTransformer model IDs; defaults to PREFILTER_TRANSFORMERS.
            device (str | None): torch device string; None means auto-detect.
            strategy (str): how to combine per-encoder hit sets: "majority" (an item must appear in at least min_votes encoders),
                "union" (any encoder) or "intersect" (all encoders).
            top_k (int): hard cap on candidates returned per encoder.
            min_votes (int): vote threshold for the majority strategy.
            S (int): KneeLocator sensitivity; lower means more aggressive pruning.

        Returns:
            None: nothing; it sets the instance attributes.

        Raises:
            ValueError: if strategy is not one of the three allowed values.
        """
        if strategy not in ("union", "majority", "intersect"):
            raise ValueError(strategy)
        self.terms      = tuple(combined_list)
        self.model_names = list(model_names or PREFILTER_TRANSFORMERS)
        self.device     = device
        self.strategy   = strategy
        self.top_k      = top_k
        self.min_votes  = min_votes
        self.S          = S
        self._models    = self._vecs = None  # populated by warm_up()

    def warm_up(self, verbose=True):
        """Load all transformers and encode the full candidate universe into VRAM.

        Stores per-model embedding matrices in ``self._vecs`` (shape ``(N, dim)``)
        so that ``prefilter()`` calls only need to encode the query vector: the
        universe is never re-encoded.

        Args:
            verbose (bool): Print a per-model load/encode summary to stdout.

        Side effects:
            Sets ``self._models`` (list of ``(name, SentenceTransformer)`` pairs)
            and ``self._vecs`` (dict ``{model_name: np.ndarray}``).

        Returns:
            None: nothing; it fills self._models and self._vecs.
        """
        from sentence_transformers import SentenceTransformer
        if verbose:
            print(f"[prefilter] {len(self.model_names)} transformers | "
                  f"S={self.S} top_k={self.top_k} strategy={self.strategy} min_votes={self.min_votes}")
        self._models, self._vecs = [], {}
        for name in self.model_names:
            t0 = time.perf_counter()
            m = SentenceTransformer(name, **({"device": self.device} if self.device else {}))
            v = m.encode(list(self.terms), normalize_embeddings=True,
                         show_progress_bar=False).astype(np.float16)
            self._models.append((name, m))
            self._vecs[name] = v
            if verbose:
                print(f"  encoded universe with {name} (shape={v.shape}) in {time.perf_counter()-t0:.1f}s")

    def _hits(self, name):
        """Return hit indices and diagnostic stats for one encoder's similarity scores.

        Applies a data-adaptive knee threshold (KneeLocator with sensitivity ``self.S``)
        to the cosine similarity vector, then hard-caps at ``self.top_k``.
        Falls back to a fixed threshold of 0.75 if KneeLocator fails.

        Args:
            name (str): Full model name key in ``self._vecs``; the corresponding
                  query vector must already be stored in ``self._last_q[name]``.

        Returns:
            Tuple ``(hit_index_set, stats_dict)`` where *hit_index_set* is a set of
            integer indices into ``self.terms``, and *stats_dict* contains
            ``knee_threshold``, ``above_knee``, ``after_topk``, and ``max_sim``.
        """
        sims = self._vecs[name] @ self._last_q[name]   # cosine sims (L2-normalised)
        try:
            thr = float(utility.knee_threshold(sims, S=self.S))
        except Exception:
            thr = 0.75
        above = [(i, float(s)) for i, s in enumerate(sims) if s >= thr]
        n = len(above)
        # Keep deterministic ordering regardless of top_k usage.
        above = sorted(above, key=lambda x: (-x[1], x[0]))
        if self.top_k and n > self.top_k:
            above = above[:self.top_k]
        return (
            {i for i, _ in above},
            {"knee_threshold": thr, "above_knee": n,
             "after_topk": len(above), "max_sim": float(sims.max()) if len(sims) else 0.},
        )

    def prefilter(self, term) -> list[str]:
        """Return the filtered candidate list for a query term.

        Thin wrapper around ``prefilter_with_stats`` that discards the per-encoder
        diagnostics for callers that only need the candidate list.

        Args:
            term (str): Query string to search for (e.g. ``"Asthma"``).

        Returns:
            List of candidate strings from ``self.terms`` that passed the
            majority-vote (or union/intersect) threshold.
        """
        return self.prefilter_with_stats(term)[0]

    def prefilter_with_stats(self, term) -> tuple[list[str], dict]:
        """Return the filtered candidate list and per-encoder diagnostics for a query term.

        Encodes *term* with every loaded transformer, calls ``_hits()`` for each,
        then merges the per-encoder hit-index sets according to ``self.strategy``.

        Args:
            term (str): Query string to search for (e.g. ``"Asthma"``).

        Returns:
            Tuple ``(candidates, stats)`` where:
            - *candidates* is a list of strings from ``self.terms``.
            - *stats* is a dict with keys ``"encoders"`` (per-model threshold/count info),
              ``"strategy"``, ``"min_votes"``, ``"top_k"``, ``"universe_size"``,
              and ``"final_size"``.
        """
        if self._models is None:
            self.warm_up(verbose=False)
        self._last_q = {}
        per_enc, stats = [], {}
        for name, m in self._models:
            self._last_q[name] = m.encode(term, normalize_embeddings=True,
                                          show_progress_bar=False).astype(np.float16)
            h, s = self._hits(name)
            per_enc.append(h)
            stats[name] = s
        # Merge hit sets according to the chosen combination strategy
        if self.strategy == "union":
            merged = set().union(*per_enc)
        elif self.strategy == "intersect":
            merged = set.intersection(*per_enc) if per_enc else set()
        else:  # majority: keep indices that appear in ≥ min_votes encoders
            merged = {i for i, n in Counter(i for s in per_enc for i in s).items()
                      if n >= self.min_votes}
        cands = [self.terms[i] for i in sorted(merged)]
        return cands, {"encoders": stats, "strategy": self.strategy,
                       "min_votes": self.min_votes, "top_k": self.top_k,
                       "universe_size": len(self.terms), "final_size": len(cands)}

    def evaluate_encoders(self, kv: dict, verbose=True):
        """Evaluate each encoder independently to measure per-encoder retrieval quality.

        Runs each loaded encoder in isolation against every term in *kv*, reusing
        the warm universe matrices so the universe is never re-encoded.

        Args:
            kv (dict[str, set[str]]): ``{term: gold_synonym_set}`` ground-truth mapping.
            verbose (bool): Print per-term P/R/F1 and total wall time for each encoder.

        Returns:
            Tuple ``(stats_df, caches)`` where:

            - *stats_df*: DataFrame with columns
              ``encoder, term, precision, recall, f1, candidates, universe_size, latency``.
            - *caches*: ``{encoder_short_name: {term: [candidate_strings]}}``;
              pass to ``evaluate_encoder_combinations()`` to score every union-combination.
        """
        
        import pandas as pd
        if self._models is None:
            self.warm_up(verbose=verbose)
        univ = {normalize(x) for x in self.terms if normalize(x)}
        rows = []
        caches: dict[str, dict] = {}
        for name, m in self._models:
            short = name.split("/")[-1]
            if verbose:
                print(f"\n=== [Encoder] {short} ===")
            t_enc = time.perf_counter()
            caches[short] = {}
            for term, gold in kv.items():
                t0 = time.perf_counter()
                # Encode query and dot-product against the pre-built universe matrix
                q = m.encode(term, normalize_embeddings=True, show_progress_bar=False).astype(np.float16)
                sims = self._vecs[name] @ q
                try:
                    thr = float(utility.knee_threshold(sims, S=self.S))
                except Exception:
                    thr = 0.75
                above = [(i, float(s)) for i, s in enumerate(sims) if s >= thr]
                # Keep deterministic ordering regardless of top_k usage.
                above = sorted(above, key=lambda x: (-x[1], x[0]))
                if self.top_k and len(above) > self.top_k:
                    above = above[:self.top_k]
                cands = [self.terms[i] for i, _ in above]
                caches[short][term] = cands
                prec, rec, f1 = _prf(_norm_set(gold) & univ, {normalize(c) for c in cands})
                lat = time.perf_counter() - t0
                rows.append({"encoder": short, "term": term, "recall": rec, "precision": prec,
                             "f1": f1, "candidates": len(cands),
                             "universe_size": len(univ), "latency": lat})
                if verbose:
                    print(f"  [{term:<36}] P={prec:.3f} R={rec:.3f} F1={f1:.3f} | {lat:.2f}s pn={len(cands)}")
            if verbose:
                print(f"  [total wall time: {time.perf_counter()-t_enc:.1f}s]")
        return pd.DataFrame(rows), caches


# Encoder combination search

def evaluate_encoder_combinations(caches: dict, kv: dict, combined: list, verbose=False):
    """Score every possible union-combination of encoders to find the best ensemble.

    Tests all 2^n - 1 non-empty subsets of the provided encoders.  For 6 encoders
    this evaluates 63 combinations.  Each combination takes the union of candidate
    sets from its constituent encoders before computing P/R/F1.

    Args:
        caches (dict[str, dict[str, list[str]]]): ``{encoder_short: {term: [candidates]}}`` from ``evaluate_encoders()``.
        kv (dict[str, set[str]]): ``{term: gold_synonym_set}`` ground-truth mapping.
        combined (list[str]): Full universe list (used to build the normalised universe set).
        verbose (bool): Print each combination's F1/R as it is scored.

    Returns:
        DataFrame sorted by *mean_f1* descending with columns
        ``encoders, n_encoders, mean_f1, mean_recall, mean_precision, mean_candidates``
        plus per-term ``f1_{term}`` and ``R_{term}`` columns for detailed inspection.
    """
    import pandas as pd
    from itertools import combinations

    # Build the normalised universe set for metric computation
    univ = set()
    for x in combined:
        n = normalize(x)
        if n:
            univ.add(n)

    encoder_names = list(caches.keys())
    rows = []

    # Try every possible subset size: 1 encoder, 2 encoders, ..., all encoders
    for size in range(1, len(encoder_names) + 1):
        for combo in combinations(encoder_names, size):
            label = " + ".join(combo)

            # Score this encoder combination on every query term
            per_term = {}
            for term, gold in kv.items():

                # Collect candidates from all encoders in this combination
                union_cands = set()
                for enc in combo:
                    for c in caches[enc].get(term, []):
                        union_cands.add(normalize(c))

                prec, rec, f1 = _prf(_norm_set(gold) & univ, union_cands)
                per_term[term] = {
                    "f1":         f1,
                    "recall":     rec,
                    "precision":  prec,
                    "candidates": len(union_cands),
                }

            # Average each metric across all terms
            n_terms = len(per_term)
            mean_f1         = sum(v["f1"]         for v in per_term.values()) / n_terms
            mean_recall     = sum(v["recall"]     for v in per_term.values()) / n_terms
            mean_precision  = sum(v["precision"]  for v in per_term.values()) / n_terms
            mean_candidates = sum(v["candidates"] for v in per_term.values()) / n_terms

            row = {
                "encoders":        label,
                "n_encoders":      size,
                "mean_f1":         mean_f1,
                "mean_recall":     mean_recall,
                "mean_precision":  mean_precision,
                "mean_candidates": mean_candidates,
            }

            # Add one column per term so notebooks can inspect per-disease/gene results
            for term, v in per_term.items():
                row[f"f1_{term}"] = v["f1"]
                row[f"R_{term}"]  = v["recall"]

            rows.append(row)

            if verbose:
                print(f"  [{size} encoder(s)] {label:<80s}  F1={mean_f1:.3f}  R={mean_recall:.3f}")

    # Return best combination first
    df = pd.DataFrame(rows)
    return df.sort_values("mean_f1", ascending=False).reset_index(drop=True)


# Prefilter candidate cache helper

def precompute_candidates(prefilter: EmbeddingPrefilter, entity_list: list[str], verbose=True) -> dict:
    """Run the prefilter on every entity term once and return a candidates cache.

    Amortises the per-term semantic search across multiple model runs: pass
    the returned dict as ``candidates_dict=`` to any ``run_*`` function so each
    model uses pre-computed candidate sets instead of the full universe.

    Args:
        prefilter (EmbeddingPrefilter): A warmed-up ``EmbeddingPrefilter`` instance.
        entity_list (list[str]): List of query terms to pre-compute candidates for.
        verbose (bool): Print per-term candidate counts and total elapsed time.

    Returns:
        Dict ``{term: candidate_list}``: the prefilter output for every term.
    """
    t0 = time.perf_counter()
    result = {}
    for term in entity_list:
        candidates = prefilter.prefilter(term)
        result[term] = candidates
        if verbose:
            print(f"  [{term:<36}] → {len(candidates):>4d} candidates")
    if verbose:
        print(f"  Done in {time.perf_counter()-t0:.1f}s for {len(entity_list)} terms")
    return result


# Ensemble helpers

def ensemble_for_term(fc, term, members, strategy="union", k=None) -> set[str]:
    """Combine predictions from multiple models for a single term.

    Args:
        fc (dict): ``final_candidates`` dict populated by ``_record()``.
        term (str): Query entity string to look up in *fc*.
        members (list[str]): List of model labels whose predictions to combine.
        strategy (str): ``"union"`` | ``"intersect"`` | ``"majority"``.
        k (int | None): Minimum vote count for majority strategy (default 1, equivalent to union).

    Returns:
        Set of normalised synonym strings from the combined model predictions.
    """
    sets = [_norm_set(fc[term].get(m, set())) for m in members]
    if strategy == "union":
        return set().union(*sets) if sets else set()
    if strategy == "intersect":
        return set.intersection(*sets) if sets else set()
    # majority: keep items that appear in ≥ k model predictions
    v: Counter[str] = Counter(x for s in sets for x in s)
    return {x for x, n in v.items() if n >= (k or 1)}

# Hand-picked ensemble configurations used in the benchmark §10 summary section.
# Each tuple: (label, member_list, strategy, k).
DEFAULT_ENSEMBLES = [
    ("BC-Final ∪ mistral ∪ phi4 ∪ qwen2.5-coder", ["BC-Final", "mistral:7b", "phi4:14b", "qwen2.5-coder:7b"], "union",     None),
    ("BC-Final ∪ mistral ∪ phi4",                  ["BC-Final", "mistral:7b", "phi4:14b"],                      "union",     None),
    ("phi4 ∪ mistral ∪ qwen2.5-coder",             ["phi4:14b", "mistral:7b", "qwen2.5-coder:7b"],              "union",     None),
    ("phi4 ∪ mistral",                             ["phi4:14b", "mistral:7b"],                                   "union",     None),
    ("≥2 of {phi4,mistral,qwen2.5-coder}",         ["phi4:14b", "mistral:7b", "qwen2.5-coder:7b"],              "majority",  2),
    ("phi4 ∩ mistral",                             ["phi4:14b", "mistral:7b"],                                   "intersect", None),
    ("BC-Final ∪ OpenBioLLM-8B ∪ phi4",            ["BC-Final", "OpenBioLLM-8B", "phi4:14b"],                   "union",     None),
]


# Top-level per-model runner functions
# These are the primary API called by notebook cells.

def run_ollama_model(label, tag, entity_list, kv, combined, category, fc, rows, *,
                     candidates_dict=None, skip_slow=False, unload_after=True, verbose=True):
    """Run one Ollama model over all entity terms and record the results.

    Args:
        label (str): display name used as the method key in the metric rows.
        tag (str): Ollama model tag (e.g. "phi4:14b").
        entity_list (list[str]): terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category string forwarded to the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        skip_slow (bool): skip the model if its label is in SLOW_LLMS.
        unload_after (bool): evict the model from Ollama VRAM after all terms.
        verbose (bool): print per-term progress.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    if _should_skip(label, skip_slow, verbose):
        return

    base = _ollama_base_url()
    univ = {normalize(x) for x in combined if normalize(x)}
    first_call = True

    if verbose:
        print(f"=== [Ollama] {label} ===")

    for term in entity_list:
        gold = kv.get(term, set())
        if not gold:
            continue

        if term not in fc:
            fc[term] = {"ground_truth": gold, "latency": {}}

        candidates = candidates_dict[term] if (candidates_dict and term in candidates_dict) else combined
        pn = len(candidates) if (candidates_dict and term in candidates_dict) else None

        timeout = 180. if first_call else 60.
        first_call = False

        try:
            kept, lat = _ollama_filter_one(base, tag, category, term, candidates, timeout=timeout)
        except Exception as e:
            print(f"  [{term}] ERROR {e}")
            kept, lat = [], 0.0

        _record(fc, rows, univ, term, label, set(kept), lat, pn, verbose=verbose)

    if unload_after and tag not in PROTECTED_MODELS:
        _ollama_unload(tag)
        if verbose:
            print(f"  [{label}] unloaded from GPU")
    elif unload_after and verbose:
        print(f"  [{label}] kept loaded (PROTECTED_MODELS)")


def run_cloud_model(label, fn_name, extra_kw, entity_list, kv, combined, category, fc, rows, *,
                    candidates_dict=None, skip_slow=False, verbose=True):
    """Run one cloud LLM over all entity terms and record the results.

    Args:
        label (str): display name and method key (e.g. "nemo-12b").
        fn_name (str): provider-routing key (e.g. "return_openrouter_member").
        extra_kw (dict[str, Any]): keyword arguments forwarded to _cloud_filter_one; must include "model".
        entity_list (list[str]): query terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category label forwarded in the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        skip_slow (bool): skip the model if its label is in SLOW_LLMS.
        verbose (bool): print per-term progress.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    if _should_skip(label, skip_slow, verbose):
        return

    univ = {normalize(x) for x in combined if normalize(x)}

    if verbose:
        print(f"=== [Cloud] {label} ({fn_name}) ===")

    for term in entity_list:
        gold = kv.get(term, set())
        if not gold:
            continue

        if term not in fc:
            fc[term] = {"ground_truth": gold, "latency": {}}

        candidates = candidates_dict[term] if (candidates_dict and term in candidates_dict) else combined
        pn = len(candidates) if (candidates_dict and term in candidates_dict) else None

        try:
            kept, lat, _meta = _cloud_filter_one(fn_name, category, term, candidates, **extra_kw)
        except Exception as e:
            print(f"  [{term}] ERROR {e}")
            kept, lat = [], 0.0

        _record(fc, rows, univ, term, label, set(kept), lat, pn, verbose=verbose)


def run_bio_hf_model(label, hf_id, is_chat, entity_list, kv, combined, category, fc, rows, *,
                     candidates_dict=None, device=None, free_after=True,
                     skip_slow=False, verbose=True):
    """Run one HuggingFace bio-LLM (4-bit quantised) over all entity terms and record the results.

    Args:
        label (str): display name and method key.
        hf_id (str): HuggingFace model ID (e.g. "aaditya/Llama3-OpenBioLLM-8B").
        is_chat (bool): True if the model uses a chat template, False for plain causal-LM generation.
        entity_list (list[str]): query terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category label forwarded in the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        device (str | None): torch device string; auto-detected when None.
        free_after (bool): evict the model from GPU memory after all terms.
        skip_slow (bool): skip the model if its label is in SLOW_LLMS.
        verbose (bool): print per-term progress.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    if _should_skip(label, skip_slow, verbose):
        return

    device = device or _auto_device()
    univ = {normalize(x) for x in combined if normalize(x)}

    if verbose:
        print(f"=== [HF] {label} ({hf_id}) ===")

    for term in entity_list:
        gold = kv.get(term, set())
        if not gold:
            continue

        if term not in fc:
            fc[term] = {"ground_truth": gold, "latency": {}}

        candidates = candidates_dict[term] if (candidates_dict and term in candidates_dict) else combined
        pn = len(candidates) if (candidates_dict and term in candidates_dict) else None

        try:
            kept, lat = _hf_bio_filter_one(label, hf_id, is_chat, category, term, candidates, device)
        except Exception as e:
            print(f"  [{term}] ERROR {e}")
            kept, lat = [], 0.0

        _record(fc, rows, univ, term, label, set(kept), lat, pn, verbose=verbose)

    if free_after and (hf_id, device) in _HF_BIO_CACHE:
        del _HF_BIO_CACHE[(hf_id, device)]
        import torch
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if verbose:
            print(f"  [{label}] evicted from HF cache")


# Per-encoder LLM evaluation

def run_per_encoder(label, runner, runner_args, entity_list, kv, combined, category,
                    tf_caches: dict, *, verbose=True, **runner_kwargs):
    """Run one LLM against each encoder's candidate set independently.

    Instead of using the full universe or the combined-encoder prefilter, this
    runs the LLM once per encoder using only that encoder's candidates.  This
    shows which encoder's selection quality best serves a specific model.

    Args:
        label (str): Display name for the model being tested.
        runner (Callable): One of ``run_cloud_model``, ``run_ollama_model``, ``run_bio_hf_model``.
        runner_args (tuple): Positional args inserted after *label* and before
                        ``(entity_list, kv, combined, category, fc, rows)``.
                        e.g. for cloud: ``(fn_name, extra_kw)``; for Ollama: ``(tag,)``.
        entity_list (list[str]): Query terms to evaluate.
        kv (dict[str, set[str]]): ``{term: gold_synonym_set}`` ground-truth mapping.
        combined (list[str]): Full candidate universe (list of strings).
        category (str): Category label forwarded to the LLM prompt.
        tf_caches (dict[str, dict[str, list[str]]]): ``{encoder_short: {term: [candidates]}}`` from ``evaluate_encoders()``.
        verbose (bool): Print per-term progress and the per-encoder summary table.
        **runner_kwargs (Any): Forwarded verbatim to *runner* (e.g. ``device=``, ``skip_slow=``).

    Returns:
        DataFrame with columns ``encoder, method, query, precision, recall, f1,
        latency, prefilter_size``.  Also prints a per-encoder summary table.
    """
    import pandas as pd
    all_rows = []
    for enc, enc_cache in tf_caches.items():
        if verbose:
            print(f"\n{'─'*60}\n[encoder: {enc}]\n{'─'*60}")
        fc_tmp: dict = {}
        rows_tmp: list = []
        runner(label, *runner_args, entity_list, kv, combined, category,
               fc_tmp, rows_tmp, candidates_dict=enc_cache, verbose=verbose, **runner_kwargs)
        for r in rows_tmp:
            r = dict(r)
            r["encoder"] = enc
            all_rows.append(r)

    df_enc = pd.DataFrame(all_rows)
    if df_enc.empty:
        return df_enc

    # Print a compact summary: one row per encoder, metrics averaged across terms
    agg = (df_enc.groupby("encoder")
                 .agg(P=("precision", "mean"), R=("recall", "mean"),
                      F1=("f1", "mean"), lat=("latency", "mean"),
                      pn=("prefilter_size", "mean"))
                 .sort_values("F1", ascending=False))
    print(f"\n{'═'*80}")
    print(f"  {label} — per-encoder summary (mean across all terms)")
    print(f"  {'Encoder':<50} {'P':>6} {'R':>6} {'F1':>6} {'lat':>7} {'pn':>5}")
    print(f"  {'─'*78}")
    for enc, row in agg.iterrows():
        print(f"  {enc:<50} {row.P:>6.3f} {row.R:>6.3f} {row.F1:>6.3f} {row.lat:>6.2f}s {row.pn:>5.0f}")
    print(f"{'═'*80}")
    return df_enc


# Batch model runners
# Convenience wrappers that loop over the full registry lists above.
# Useful for "run everything" cells at the top of a benchmark notebook.

def run_all_cloud_models(entity_list, kv, combined, category, fc, rows,
                         *, candidates_dict=None, skip_slow=True, verbose=True):
    """Run every model in CLOUD_LLMS sequentially.

    Args:
        entity_list (list[str]): query terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category label forwarded in the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        skip_slow (bool): skip models in SLOW_LLMS.
        verbose (bool): print per-term progress for each model.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    for label, fn_name, extra_kw in CLOUD_LLMS:
        run_cloud_model(label, fn_name, extra_kw, entity_list, kv, combined, category, fc, rows,
                        candidates_dict=candidates_dict, skip_slow=skip_slow, verbose=verbose)

def run_all_ollama_models(entity_list, kv, combined, category, fc, rows,
                          *, candidates_dict=None, skip_slow=True, unload_after=True, verbose=True):
    """Run every model in OLLAMA_LLMS sequentially.

    Args:
        entity_list (list[str]): query terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category label forwarded in the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        skip_slow (bool): skip models in SLOW_LLMS.
        unload_after (bool): evict each model from VRAM before loading the next.
        verbose (bool): print per-term progress for each model.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    for label, tag in OLLAMA_LLMS:
        run_ollama_model(label, tag, entity_list, kv, combined, category, fc, rows,
                         candidates_dict=candidates_dict, skip_slow=skip_slow,
                         unload_after=unload_after, verbose=verbose)

def run_all_bio_hf_models(entity_list, kv, combined, category, fc, rows,
                           *, candidates_dict=None, device=None, skip_slow=True, verbose=True):
    """Run every model in BIO_HF_LLMS sequentially.

    Args:
        entity_list (list[str]): query terms to evaluate.
        kv (dict[str, set[str]]): ground-truth mapping of term to gold synonym set.
        combined (list[str]): full candidate universe.
        category (str): category label forwarded in the LLM prompt.
        fc (dict): result accumulator, mutated in place.
        rows (list[dict]): metric rows accumulator, mutated in place.
        candidates_dict (dict[str, list[str]] | None): optional per-term candidate override.
        device (str | None): torch device string; auto-detected when None.
        skip_slow (bool): skip models in SLOW_LLMS.
        verbose (bool): print per-term progress for each model.

    Returns:
        None: nothing; it updates fc and rows in place.
    """
    for label, hf_id, is_chat in BIO_HF_LLMS:
        run_bio_hf_model(label, hf_id, is_chat, entity_list, kv, combined, category, fc, rows,
                         candidates_dict=candidates_dict, device=device,
                         skip_slow=skip_slow, verbose=verbose)


# Notebook analysis helpers
# These consolidate the identical analysis/plotting sections (§4-§10) across the
# disease / drug / gene benchmark notebooks into single callable functions.

def _nb_imports():
    """Import the heavy notebook-only libraries on first use.

    Returns:
        tuple[Any, Any, Any]: matplotlib.pyplot, seaborn and pandas. Python's module cache makes later calls cheap.
    """
    import matplotlib.pyplot as plt
    import seaborn as sns
    import pandas as pd
    return plt, sns, pd

def save_artifacts(category: str, final_candidates: dict, metric_rows: list,
                   nb_dir) -> "pd.DataFrame":
    """Persist benchmark results to disk and return the metric DataFrame.

    Writes two files under *nb_dir*:
    - ``pickle/<category>_llm_filter.pkl``: serialised ``final_candidates`` dict.
    - ``result/<category>_llm_filter.csv``: flat metric rows as CSV.

    Args:
        category (str): Category label used in file names (e.g. ``"disease_name"``).
        final_candidates (dict): ``{term: {label: kept_set, "ground_truth": set, "latency": {}}}``
                          as populated by ``_record``.
        metric_rows (list[dict]): List of per-*(term, method)* metric dicts from ``_record``.
        nb_dir (str | pathlib.Path): Notebook directory (``Path`` or str); ``pickle/`` and ``result/``
                          sub-directories must already exist.

    Returns:
        ``pd.DataFrame`` built from *metric_rows*.
    """
    import pickle
    _, _, pd = _nb_imports()
    nb_dir = Path(nb_dir)
    with open(nb_dir / "pickle" / f"{category}_llm_filter.pkl", "wb") as fh:
        pickle.dump(final_candidates, fh)
    df = pd.DataFrame(metric_rows)
    df.to_csv(nb_dir / "result" / f"{category}_llm_filter.csv", index=False)
    print(f"Saved pickle/{category}_llm_filter.pkl + result/{category}_llm_filter.csv")
    return df

def show_per_term_table(df: "pd.DataFrame", category: str):
    """Display a colour-styled per-*(method, term)* results table.

    Rows are sorted first by per-model mean F1 (best model on top), then by
    term within each model. Columns shown: method, query, precision, recall,
    f1, specificity, latency, prefilter_size.

    Args:
        df (pandas.DataFrame): Metric DataFrame as returned by ``save_artifacts``.
        category (str): Used only in the table caption string.

    Returns:
        Pandas ``Styler`` object (also rendered inline in Jupyter).
    """
    _, _, pd = _nb_imports()
    rank = df.groupby("method")["f1"].mean().sort_values(ascending=False).reset_index()
    rank.columns = ["method", "mean_f1"]
    df2 = df.merge(rank, on="method")
    df2 = df2.sort_values(["mean_f1", "method", "query"],
                           ascending=[False, True, True]).reset_index(drop=True)
    show = df2[["method", "query", "precision", "recall", "f1",
                "specificity", "latency", "prefilter_size"]].copy()
    show = show.rename(columns={"latency": "lat_s", "prefilter_size": "pn",
                                  "specificity": "spec"})
    return (show.style
            .background_gradient(cmap="YlGnBu", subset=["precision", "recall", "f1"], vmin=0, vmax=1)
            .background_gradient(cmap="YlOrRd_r", subset=["lat_s"])
            .format({"precision": "{:.3f}", "recall": "{:.3f}", "f1": "{:.3f}",
                     "spec": "{:.3f}", "lat_s": "{:.2f}"})
            .set_caption(f"{category} LLM filter — per-term P / R / F1 / latency"))

def show_encoder_cross_analysis(df, final_candidates, combined_list, key_value_map,
                                 tf_df, tf_caches, category: str, nb_dir,
                                 verbose=True):
    """Plot LLM × encoder F1 and recall heatmaps and print a best-encoder summary.

    For each *(LLM, encoder)* pair, computes the F1/recall/precision of the LLM's
    output *restricted to that encoder's candidate set*: showing which encoder
    best feeds which model, without re-running any LLM calls.

    Args:
        df (pandas.DataFrame): Main metric DataFrame from ``save_artifacts``.
        final_candidates (dict): ``{term: {label: kept_set, …}}`` from ``_record``.
        combined_list (list[str]): Full candidate universe (list of strings).
        key_value_map (dict[str, set[str]]): ``{term: gold_set}`` ground-truth mapping.
        tf_df (pandas.DataFrame): Per-encoder stats DataFrame from ``evaluate_encoders``.
        tf_caches (dict[str, dict[str, list[str]]]): ``{encoder_short: {term: [candidates]}}`` from ``evaluate_encoders``.
        category (str): Used in plot titles and saved file names.
        nb_dir (str | pathlib.Path): Notebook directory; figures saved to ``figure/`` sub-directory.
        verbose (bool): Print a per-model best-encoder table to stdout.

    Returns:
        None: nothing; it saves and shows the heatmaps and prints the summary.
    """
    import itertools
    plt, sns, pd = _nb_imports()
    nb_dir = Path(nb_dir)
    univ = {normalize(x) for x in combined_list if normalize(x)}
    rows = []
    for term, gold in key_value_map.items():
        gold_n = _norm_set(gold) & univ
        if term not in final_candidates:
            continue
        _RESERVED_FC_KEYS = {"ground_truth", "latency"}
        for method, mdata in final_candidates[term].items():
            if method in _RESERVED_FC_KEYS:
                continue
            kept_n = {normalize(k) for k in (mdata if isinstance(mdata, set) else set())}
            for enc, enc_terms in tf_caches.items():
                enc_n = {normalize(c) for c in enc_terms.get(term, [])}
                eff = kept_n & enc_n
                tp = len(gold_n & eff)
                prec = tp / len(eff)   if eff    else 0.
                rec  = tp / len(gold_n) if gold_n else 0.
                f1   = 2*prec*rec/(prec+rec) if (prec+rec) else 0.
                rows.append({"method": method, "encoder": enc, "term": term,
                              "f1": f1, "recall": rec, "precision": prec,
                              "effective_kept": len(eff)})
    cross = pd.DataFrame(rows)
    agg = (cross.groupby(["method", "encoder"])
                .agg(mean_f1=("f1","mean"), mean_recall=("recall","mean"),
                     mean_precision=("precision","mean"), mean_kept=("effective_kept","mean"))
                .reset_index())
    method_order = df.groupby("method")["f1"].mean().sort_values(ascending=False).index.tolist()
    enc_order    = tf_df.groupby("encoder")["f1"].mean().sort_values(ascending=False).index.tolist()
    pivot_f1 = agg.pivot(index="method", columns="encoder", values="mean_f1").reindex(
        index=method_order, columns=enc_order)
    fig, ax = plt.subplots(figsize=(max(10, 1.8*len(enc_order)), 0.38*len(method_order)+1.5), dpi=120)
    sns.heatmap(pivot_f1, annot=True, fmt=".2f", cmap="YlGnBu", vmin=0, vmax=1,
                linewidths=0.3, ax=ax, annot_kws={"size": 7})
    ax.set_title(f"{category} — mean F1 per (LLM × encoder) [rows sorted by overall LLM F1 desc]",
                 fontweight="bold")
    ax.set_xlabel("Encoder (sorted by mean F1 desc)"); ax.set_ylabel("LLM method")
    plt.xticks(rotation=40, ha="right"); plt.tight_layout()
    plt.savefig(nb_dir/"figure"/f"{category}_llm_x_encoder_f1.png", dpi=180, bbox_inches="tight")
    plt.show()
    pivot_r = agg.pivot(index="method", columns="encoder", values="mean_recall").reindex(
        index=method_order, columns=enc_order)
    fig2, ax2 = plt.subplots(figsize=(max(10, 1.8*len(enc_order)), 0.38*len(method_order)+1.5), dpi=120)
    sns.heatmap(pivot_r, annot=True, fmt=".2f", cmap="YlGnBu", vmin=0, vmax=1,
                linewidths=0.3, ax=ax2, annot_kws={"size": 7})
    ax2.set_title(f"{category} — mean Recall per (LLM × encoder)", fontweight="bold")
    ax2.set_xlabel("Encoder"); ax2.set_ylabel("LLM method")
    plt.xticks(rotation=40, ha="right"); plt.tight_layout()
    plt.show()
    if verbose:
        lat_map = df.groupby("method")["latency"].mean().to_dict()
        print(f"\n{'Model':<35} {'Encoder':<50} {'P':>6} {'R':>6} {'F1':>6} {'pn':>5}")
        print("=" * 110)
        for method in method_order:
            first = True
            for enc in enc_order:
                sub = cross[(cross["method"]==method) & (cross["encoder"]==enc)]
                if sub.empty: continue
                enc_pn = tf_df[tf_df["encoder"]==enc]["candidates"].mean()
                label = method if first else ""
                first = False
                print(f"  {label:<33} {enc:<50} {sub['precision'].mean():>6.3f} "
                      f"{sub['recall'].mean():>6.3f} {sub['f1'].mean():>6.3f} {enc_pn:>5.0f}")
            print()

# def show_aggregate_leaderboard(df: "pd.DataFrame") -> "pd.DataFrame":
#     """Return and display a colour-styled aggregate leaderboard sorted by mean F1.

#     Groups *df* by ``method``, averages all metrics, and appends two cost columns
#     from ``MODEL_COSTS`` (``", "`` for local / Ollama / HF models not in that dict).

#     Args:
#         df: Metric DataFrame as returned by ``save_artifacts``.

#     Returns:
#         Aggregated ``pd.DataFrame`` with columns: ``f1``, ``precision``, ``recall``,
#         ``specificity``, ``latency_s``, ``n_terms``, ``in_$/1M``, ``out_$/1M``.
#         Rows are sorted by ``f1`` descending. The styled table is also rendered
#         inline in Jupyter via ``display()``.
#     """
#     _, _, pd = _nb_imports()
#     agg = df.groupby("method").agg(
#         f1=("f1","mean"), precision=("precision","mean"),
#         recall=("recall","mean"), specificity=("specificity","mean"),
#         latency_s=("latency","mean"), n_terms=("query","count"),
#     ).sort_values("f1", ascending=False)

#     # Attach cost columns (NaN for local/unknown models, shown as ", " in table)
#     agg["in_$/1M"]  = agg.index.map(lambda m: MODEL_COSTS[m][0] if m in MODEL_COSTS else float("nan"))
#     agg["out_$/1M"] = agg.index.map(lambda m: MODEL_COSTS[m][1] if m in MODEL_COSTS else float("nan"))

#     try:
#         fmt = {c: "{:.3f}" for c in ["f1","precision","recall","specificity"]}
#         fmt["latency_s"] = "{:.2f}"
#         fmt["in_$/1M"]   = lambda v: f"${v:.3f}" if not np.isnan(v) else ", "
#         fmt["out_$/1M"]  = lambda v: f"${v:.3f}" if not np.isnan(v) else ", "
#         display(
#             agg.style
#             .background_gradient(cmap="YlGnBu", subset=["f1","precision","recall","specificity"])
#             .background_gradient(cmap="YlOrRd",  subset=["out_$/1M"], vmin=0, vmax=0.5)
#             .format(fmt)
#         )
#     except NameError:
#         print(agg.to_string())
#     return agg

# def plot_f1_heatmap(df: "pd.DataFrame", agg: "pd.DataFrame", category: str, nb_dir):
#     """Plot and save a per-entity F1 heatmap (methods × query terms).

#     Args:
#         df:       Metric DataFrame from ``save_artifacts``.
#         agg:      Aggregated leaderboard from ``show_aggregate_leaderboard``
#                   (used to sort rows by mean F1 descending).
#         category: Used in the plot title and saved filename.
#         nb_dir:   Notebook directory; figure saved to ``figure/<category>_llm_filter_f1_heatmap.png``.
#     """
#     plt, sns, pd = _nb_imports()
#     pivot = df.pivot(index="method", columns="query", values="f1").reindex(index=agg.index)
#     fig, ax = plt.subplots(figsize=(14, 0.4*len(pivot)), dpi=120)
#     sns.heatmap(pivot, annot=True, fmt=".2f", cmap="YlGnBu", vmin=0, vmax=1,
#                 cbar_kws={"label":"F1"}, linewidths=0.3, ax=ax, annot_kws={"size":7})
#     ax.set_title(f"Per-{category} F1 by LLM-filter method", fontweight="bold")
#     ax.set_xlabel(""); ax.set_ylabel("Method")
#     plt.xticks(rotation=45, ha="right"); plt.tight_layout()
#     plt.savefig(Path(nb_dir)/"figure"/f"{category}_llm_filter_f1_heatmap.png",
#                 dpi=180, bbox_inches="tight")
#     plt.show()

# def plot_latency_heatmap(df: "pd.DataFrame", category: str, nb_dir):
#     """Plot and save a log-scale latency heatmap (methods × query terms).

#     Rows are sorted by mean latency ascending. After plotting, prints a warning
#     for any model whose mean latency exceeds 10 s (a candidate for ``SLOW_LLMS_INFO``).

#     Args:
#         df:       Metric DataFrame from ``save_artifacts``.
#         category: Used in the plot title and saved filename.
#         nb_dir:   Notebook directory; figure saved to
#                   ``figure/<category>_llm_filter_latency_heatmap.png``.
#     """
#     from matplotlib.colors import LogNorm
#     plt, sns, pd = _nb_imports()
#     agg_lat = df.groupby("method").agg(mean_lat=("latency","mean")).sort_values("mean_lat")
#     pivot_lat = df.pivot(index="method", columns="query", values="latency").reindex(
#         index=agg_lat.index)
#     valid = pivot_lat[pivot_lat > 0]
#     vmin = max(0.1, valid.min().min() if not valid.empty else 0.1)
#     vmax = max(vmin * 10, valid.max().max() if not valid.empty else 10)
#     fig, ax = plt.subplots(figsize=(14, 0.4*len(pivot_lat)), dpi=120)
#     sns.heatmap(pivot_lat, annot=True, fmt=".1f", cmap="YlOrRd",
#                 norm=LogNorm(vmin=vmin, vmax=vmax),
#                 cbar_kws={"label":"latency (s, log scale)"},
#                 linewidths=0.3, ax=ax, annot_kws={"size":6})
#     ax.set_title(f"Per-{category} latency by method (log-scale colour)", fontweight="bold")
#     ax.set_xlabel(""); ax.set_ylabel("Method (sorted by mean latency)")
#     plt.xticks(rotation=45, ha="right"); plt.tight_layout()
#     plt.savefig(Path(nb_dir)/"figure"/f"{category}_llm_filter_latency_heatmap.png",
#                 dpi=180, bbox_inches="tight")
#     plt.show()
#     slow = agg_lat[agg_lat["mean_lat"] > 10].copy()
#     if not slow.empty:
#         print(f"\nModels with mean latency >10s (candidates for SLOW_LLMS_INFO):")
#         for m, r in slow.iterrows():
#             tag = " [already blacklisted]" if m in SLOW_LLMS else ""
#             print(f"  {m:<30s}  mean={r['mean_lat']:>6.1f}s{tag}")

# def plot_pareto(agg: "pd.DataFrame", category: str, nb_dir):
#     """Plot and save an F1-vs-latency Pareto scatter with a log x-axis.

#     Each point is one model; top-left corner (low latency, high F1) is the
#     Pareto-optimal region.

#     Args:
#         agg:      Aggregated leaderboard DataFrame from ``show_aggregate_leaderboard``.
#         category: Used in the plot title and saved filename.
#         nb_dir:   Notebook directory; figure saved to
#                   ``figure/<category>_llm_filter_pareto.png``.
#     """
#     plt, _, _ = _nb_imports()
#     fig, ax = plt.subplots(figsize=(11, 7), dpi=120)
#     for method, row in agg.iterrows():
#         lat = row["latency_s"] if row["latency_s"] and not np.isnan(row["latency_s"]) else 0.1
#         ax.scatter(lat, row["f1"], s=60, alpha=0.7)
#         ax.annotate(method, (lat, row["f1"]), fontsize=7, xytext=(5,2), textcoords="offset points")
#     ax.set_xscale("log"); ax.set_xlabel("Latency per call (s, log scale)")
#     ax.set_ylabel("Mean F1")
#     ax.set_title(f"{category} LLM filter, F1 vs latency (top-left wins)", fontweight="bold")
#     ax.grid(alpha=0.3); plt.tight_layout()
#     plt.savefig(Path(nb_dir)/"figure"/f"{category}_llm_filter_pareto.png",
#                 dpi=180, bbox_inches="tight")
#     plt.show()

def show_precision_leaderboard(df: "pd.DataFrame", agg: "pd.DataFrame"):
    """Display a precision-first leaderboard for high-specificity model selection.

    Models with fewer than 5 kept items in total are left out (this avoids a vacuous precision of 1.0 from models that kept nothing),
    and the rest are sorted by precision descending. The top 15 rows are shown.

    Args:
        df (pandas.DataFrame): metric DataFrame from save_artifacts (used to compute kept_total).
        agg (pandas.DataFrame): aggregated leaderboard with precision, recall, f1, specificity and latency_s columns.

    Returns:
        None: nothing; it displays the styled table in Jupyter, or prints it as text.
    """
    _, _, pd = _nb_imports()
    totals = df.groupby("method")[["tp","fp"]].sum().sum(axis=1)
    ap = agg.copy()
    ap["kept_total"] = totals
    ap = ap[ap["kept_total"] >= 5].sort_values("precision", ascending=False)
    result = ap[["precision","recall","f1","specificity","latency_s","kept_total"]].head(15)
    try:
        display(result.style.background_gradient(
            cmap="YlGnBu", subset=["precision","f1","specificity"]).format(precision=3))
    except NameError:
        print(result.to_string())

def explore_ensembles(df: "pd.DataFrame", final_candidates: dict,
                      combined_list: list, category: str) -> "pd.DataFrame":
    """Evaluate the hand-picked ``DEFAULT_ENSEMBLES`` and display aggregate P/R/F1.

    Args:
        df (pandas.DataFrame): Metric DataFrame (used only for the universe; not directly scored).
        final_candidates (dict): ``{term: {label: kept_set, …}}`` from ``_record``.
        combined_list (list[str]): Full candidate universe (list of strings).
        category (str): Used only in display output.

    Returns:
        Aggregated ``pd.DataFrame`` with one row per ensemble configuration and
        columns ``f1``, ``precision``, ``recall``, ``specificity``, sorted by F1 desc.
        Also displayed inline in Jupyter.
    """
    _, _, pd = _nb_imports()
    universe = {x.strip().lower() for x in combined_list if x.strip()}
    rows = []
    # collect every model label that was actually run (skip the reserved keys)
    _run_methods = set()
    for fc_data in final_candidates.values():
        for key in fc_data:
            if key not in ("ground_truth", "latency"):
                _run_methods.add(key)

    for label, members, strat, k in DEFAULT_ENSEMBLES:
        # Skip this ensemble if any of its members were not run
        all_present = True
        for m in members:
            if m not in _run_methods:
                all_present = False
                break
        if not all_present:
            continue
        for term in final_candidates:
            gt = final_candidates[term]["ground_truth"]
            kept = ensemble_for_term(final_candidates, term, members, strat, k)
            m = compute_metrics(gt, kept, universe)
            rows.append({"method": label, "query": term, **m})
    edf = pd.DataFrame(rows)
    eagg = edf.groupby("method").agg(
        f1=("f1","mean"), precision=("precision","mean"),
        recall=("recall","mean"), specificity=("specificity","mean"),
    ).sort_values("f1", ascending=False)
    try:
        display(eagg.style.background_gradient(cmap="YlGnBu").format(precision=3))
    except NameError:
        print(eagg.to_string())
    return eagg

def find_best_3model_combos(df: "pd.DataFrame", final_candidates: dict, combined_list: list,
                             category: str, nb_dir, *, p_floor=0.9, r_floor=0.4) -> "pd.DataFrame":
    """Exhaustively search all C(N, 3) 3-model majority-vote ensembles.

    Eligible models must satisfy ``mean_precision > p_floor`` AND
    ``mean_recall > r_floor``.  For each 3-model combination, majority vote
    (≥2 of 3) is applied per term and F1 is averaged across all terms.

    Args:
        df (pandas.DataFrame): Metric DataFrame from ``save_artifacts``.
        final_candidates (dict): ``{term: {label: kept_set, …}}`` from ``_record``.
        combined_list (list[str]): Full candidate universe.
        category (str): Used in output file names and display.
        nb_dir (str | pathlib.Path): Notebook directory; results saved to
                          ``result/<category>_ensemble_majority3.csv``.
        p_floor (float): Minimum mean precision for eligibility (default 0.9).
        r_floor (float): Minimum mean recall for eligibility (default 0.4).

    Returns:
        DataFrame of all evaluated combos sorted by F1 desc, with columns
        ``combo``, ``n_members``, ``precision``, ``recall``, ``f1``, ``specificity``.
        Returns an empty DataFrame when fewer than 3 models are eligible.
    """
    from itertools import combinations
    _, _, pd = _nb_imports()
    agg_pr = df.groupby("method").agg(
        precision=("precision","mean"), recall=("recall","mean"), f1=("f1","mean"),
    ).sort_values("f1", ascending=False)
    eligible = agg_pr[(agg_pr["precision"] > p_floor) & (agg_pr["recall"] > r_floor)]
    eligible_models = eligible.index.tolist()
    print(f"Eligible models (P > {p_floor}, R > {r_floor}): {len(eligible_models)}")
    for m in eligible_models:
        r = eligible.loc[m]
        print(f"  - {m:<30s}  P={r['precision']:.3f}  R={r['recall']:.3f}  F1={r['f1']:.3f}")
    if len(eligible_models) < 3:
        print(f"\nNeed >= 3 eligible models. Got {len(eligible_models)}. Skipping combo search.")
        return pd.DataFrame()
    universe = {x.strip().lower() for x in combined_list if x.strip()}
    combos = list(combinations(eligible_models, 3))
    print(f"\nEvaluating {len(combos)} 3-model majority(>=2) combinations...")
    combo_rows = []
    for combo in combos:
        per_term = [compute_metrics(final_candidates[t]["ground_truth"],
                                   ensemble_for_term(final_candidates, t, list(combo), "majority", k=2),
                                   universe)
                    for t in final_candidates]
        sub = pd.DataFrame(per_term)
        combo_rows.append({"combo": " + ".join(combo), "n_members": len(combo),
                            "precision": sub["precision"].mean(), "recall": sub["recall"].mean(),
                            "f1": sub["f1"].mean(), "specificity": sub["specificity"].mean()})
    combo_df = pd.DataFrame(combo_rows).sort_values("f1", ascending=False).reset_index(drop=True)
    save_path = Path(nb_dir)/"result"/f"{category}_ensemble_majority3.csv"
    combo_df.to_csv(save_path, index=False)
    print(f"\nTop 15 ensembles by F1:")
    try:
        display(combo_df.head(15).style.background_gradient(
            cmap="YlGnBu", subset=["precision","recall","f1","specificity"]).format(precision=3))
    except NameError:
        print(combo_df.head(15).to_string())
    print(f"\nSaved {len(combo_df)} combos to result/{category}_ensemble_majority3.csv")
    return combo_df

# def sweep_ensemble_thresholds(df: "pd.DataFrame", final_candidates: dict, combined_list: list,
#                                category: str, nb_dir,
#                                p_floors=(0.80, 0.85, 0.90, 0.95),
#                                r_floors=(0.20, 0.30, 0.40, 0.50, 0.60)):
#     """Grid-search eligibility threshold floors for 3-model majority ensembles.

#     For each ``(p_floor, r_floor)`` cell in the grid, finds the best majority-vote
#     F1 across all C(N, 3) eligible-model combinations and saves two heatmaps:
#     best F1 and eligible-model count.

#     Args:
#         df:               Metric DataFrame from ``save_artifacts``.
#         final_candidates: ``{term: {label: kept_set, ...}}`` from ``_record``.
#         combined_list:    Full candidate universe.
#         category:         Used in output file names.
#         nb_dir:           Notebook directory; CSV and PNGs saved under ``result/``
#                           and ``figure/`` respectively.
#         p_floors:         Precision thresholds to sweep (default 0.80–0.95).
#         r_floors:         Recall thresholds to sweep (default 0.20–0.60).
#     """
#     from itertools import combinations
#     plt, sns, pd = _nb_imports()
#     agg_pr = df.groupby("method").agg(precision=("precision","mean"), recall=("recall","mean"))
#     universe = {x.strip().lower() for x in combined_list if x.strip()}
#     sweep_rows = []
#     for pf in p_floors:
#         for rf in r_floors:
#             elig = agg_pr[(agg_pr["precision"] > pf) & (agg_pr["recall"] > rf)]
#             n = len(elig)
#             if n < 3:
#                 sweep_rows.append({"P_floor":pf,"R_floor":rf,"n_eligible":n,"n_combos":0,
#                                    "best_f1":np.nan,"best_precision":np.nan,"best_recall":np.nan,
#                                    "best_combo":",  (need >= 3)"}); continue
#             best = {"f1": -1}
#             for combo in combinations(elig.index.tolist(), 3):
#                 per_term = [compute_metrics(final_candidates[t]["ground_truth"],
#                                            ensemble_for_term(final_candidates, t, list(combo), "majority", k=2),
#                                            universe)
#                             for t in final_candidates]
#                 sub = pd.DataFrame(per_term)
#                 f1 = sub["f1"].mean()
#                 if f1 > best["f1"]:
#                     best = {"f1":f1,"precision":sub["precision"].mean(),
#                             "recall":sub["recall"].mean(),"combo":" + ".join(combo)}
#             sweep_rows.append({"P_floor":pf,"R_floor":rf,"n_eligible":n,
#                                 "n_combos":len(list(combinations(elig.index.tolist(),3))),
#                                 "best_f1":best["f1"],"best_precision":best["precision"],
#                                 "best_recall":best["recall"],"best_combo":best["combo"]})
#     sweep_df = pd.DataFrame(sweep_rows)
#     out = Path(nb_dir)/"result"/f"{category}_ensemble_sweep.csv"
#     sweep_df.to_csv(out, index=False)
#     print(f"Saved {len(sweep_df)} sweep points to result/{category}_ensemble_sweep.csv")
#     pivot_f1 = sweep_df.pivot(index="P_floor", columns="R_floor", values="best_f1")
#     pivot_n  = sweep_df.pivot(index="P_floor", columns="R_floor", values="n_eligible")
#     fig, axes = plt.subplots(1, 2, figsize=(14, 4.5), dpi=120)
#     sns.heatmap(pivot_f1, annot=True, fmt=".3f", cmap="YlGnBu", vmin=0, vmax=1,
#                 ax=axes[0], linewidths=0.4, linecolor="white")
#     axes[0].set_title("Best 3-model majority F1 by threshold floors", fontweight="bold")
#     axes[0].set_xlabel("Recall floor"); axes[0].set_ylabel("Precision floor")
#     sns.heatmap(pivot_n, annot=True, fmt="d", cmap="Purples",
#                 ax=axes[1], linewidths=0.4, linecolor="white")
#     axes[1].set_title("Eligible-model count (must be >=3 to enumerate combos)", fontweight="bold")
#     axes[1].set_xlabel("Recall floor"); axes[1].set_ylabel("Precision floor")
#     plt.tight_layout()
#     plt.savefig(Path(nb_dir)/"figure"/f"{category}_ensemble_sweep.png",
#                 dpi=180, bbox_inches="tight")
#     plt.show()
#     valid = sweep_df.dropna(subset=["best_f1"])
#     if not valid.empty:
#         top = valid.loc[valid["best_f1"].idxmax()]
#         print(f"\n* Best overall: P_floor={top['P_floor']:.2f}, R_floor={top['R_floor']:.2f} "
#               f"-> F1={top['best_f1']:.3f}  combo={top['best_combo']}")

# def plot_f1_boxplot(df: "pd.DataFrame", agg: "pd.DataFrame", category: str,
#                     nb_dir, *, n_top=15):
#     """Plot and save a box + strip plot of per-entity F1 for the top-N methods.

#     Rows are ordered by mean F1 descending (best model on the left).
#     Each dot in the strip plot is one query term.

#     Args:
#         df:       Metric DataFrame from ``save_artifacts``.
#         agg:      Aggregated leaderboard (used for top-N ranking order).
#         category: Used in the plot title and saved filename.
#         nb_dir:   Notebook directory; figure saved to
#                   ``figure/<category>_llm_filter_boxplot.png``.
#         n_top:    Number of top-ranked methods to include (default 15).
#     """
#     plt, sns, pd = _nb_imports()
#     top = agg.head(n_top).index.tolist()
#     fig, ax = plt.subplots(figsize=(13, 6), dpi=120)
#     sub = df[df["method"].isin(top)].copy()
#     sub["method"] = pd.Categorical(sub["method"], categories=top, ordered=True)
#     sns.boxplot(data=sub, x="method", y="f1", ax=ax, palette="YlGnBu")
#     sns.stripplot(data=sub, x="method", y="f1", ax=ax, color="black", size=3, alpha=0.5)
#     ax.set_title(f"{category}, F1 distribution (top-{n_top} LLM-filter methods)",
#                  fontweight="bold")
#     ax.set_xlabel(""); ax.set_ylabel("F1")
#     plt.xticks(rotation=45, ha="right"); plt.tight_layout()
#     plt.savefig(Path(nb_dir)/"figure"/f"{category}_llm_filter_boxplot.png",
#                 dpi=180, bbox_inches="tight")
#     plt.show()
