# MeetIQ Benchmark AI Price Sources

- **Price table version:** `v2-2026-12-06`
- **Retrieved at:** `2026-12-06`
- **Pricing basis:** `list-price equivalent`
- **Rule:** Values come strictly from official provider domains; currencies are never converted or added together. Models without an exact match on the provider's official pricing page remain `UNVERIFIED` with `price: null`.

| Provider | Model | Dimension | Tier | Price | Currency | Billing Unit | Applies to App | Source URL | Retrieved | Status |
| --- | --- | --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| `gemini` | `gemini-3.6-flash` | `text_input` | Paid Standard (through 2026-12-31) | `0.75` | `USD` | USD per 1M tokens | `True` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `audio_input` | Paid Standard (through 2026-12-31) | `0.75` | `USD` | USD per 1M tokens | `True` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `output_and_thinking` | Paid Standard (through 2026-12-31) | `3.75` | `USD` | USD per 1M tokens | `True` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `text_input` | Free Tier | `0.0` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `output_and_thinking` | Free Tier | `0.0` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `cached_input` | Paid Standard (through 2026-12-31) | `0.075` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `batch_input` | Paid Batch (through 2026-12-31) | `0.375` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-3.6-flash` | `batch_output` | Paid Batch (through 2026-12-31) | `1.875` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-3.6-flash | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-embedding-001` | `embedding_input` | Paid Standard | `0.15` | `USD` | USD per 1M tokens | `True` | https://aistudio.google.com/docs/pricing#gemini-embedding | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-embedding-001` | `embedding_input` | Free Tier | `0.0` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-embedding | `2026-12-06` | **VERIFIED** |
| `gemini` | `gemini-embedding-001` | `batch_embedding_input` | Paid Batch | `0.075` | `USD` | USD per 1M tokens | `False` | https://aistudio.google.com/docs/pricing#gemini-embedding | `2026-12-06` | **VERIFIED** |
| `groq` | `openai/gpt-oss-120b` | `text_input` | Standard | `0.33` | `USD` | USD per 1M tokens | `True` | https://console.groq.com/docs/model/openai/gpt-oss-120b | `2026-12-06` | **VERIFIED** |
| `groq` | `openai/gpt-oss-120b` | `cached_input` | Standard | `0.17` | `USD` | USD per 1M tokens | `False` | https://console.groq.com/docs/model/openai/gpt-oss-120b | `2026-12-06` | **VERIFIED** |
| `groq` | `openai/gpt-oss-120b` | `output_and_thinking` | Standard | `0.71` | `USD` | USD per 1M tokens | `True` | https://console.groq.com/docs/model/openai/gpt-oss-120b | `2026-12-06` | **VERIFIED** |
| `jina` | `jina-embeddings-v3` | `embedding_input` | Paid Tier 1 (1B tokens pack = $50.00) | `0.05` | `USD` | USD per 1M tokens | `True` | https://billing.jina.ai/api/v1/products?billing_region=us | `2026-12-06` | **VERIFIED** |
| `jina` | `jina-embeddings-v3` | `embedding_input` | Paid Tier 2 (11B tokens pack = $500.00) | `0.04545455` | `USD` | USD per 1M tokens | `False` | https://billing.jina.ai/api/v1/products?billing_region=us | `2026-12-06` | **VERIFIED** |
| `jina` | `jina-embeddings-v3` | `embedding_input` | Free Trial (10M tokens starter pack) | `0.0` | `USD` | USD per 1M tokens | `False` | https://jina.ai/embeddings/ | `2026-12-06` | **VERIFIED** |
| `sarvam` | `saaras:v3` | `audio_stt_batch_diarized` | Pay as you go | `null` | `INR` | INR per audio minute | `True` | https://docs.sarvam.ai/api/getting-started/pricing#speech-to-text | `2026-12-06` | **UNVERIFIED** |
| `sarvam` | `sarvam-105b` | `text_input` | Serverless Introductory (all plans, through end of 2026, excl. GST) | `10.0` | `INR` | INR per 1M tokens | `True` | https://docs.sarvam.ai/api/getting-started/pricing#sarvam-models | `2026-12-06` | **VERIFIED** |
| `sarvam` | `sarvam-105b` | `cached_input` | Serverless Introductory (all plans, through end of 2026, excl. GST) | `0.25` | `INR` | INR per 1M tokens | `False` | https://docs.sarvam.ai/api/getting-started/pricing#sarvam-models | `2026-12-06` | **VERIFIED** |
| `sarvam` | `sarvam-105b` | `output` | Serverless Introductory (all plans, through end of 2026, excl. GST) | `25.0` | `INR` | INR per 1M tokens | `True` | https://docs.sarvam.ai/api/getting-started/pricing#sarvam-models | `2026-12-06` | **VERIFIED** |
