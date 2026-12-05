# MeetIQ Benchmark — Manual Provider Setup Checklist (`Before Phase 2`)

Use this checklist in your browser to create dedicated evaluation keys, confirm your exact dashboard tier/limits, and lock spend caps before running costed benchmark phases (`Phase 2+`). All URLs and steps below come strictly from official provider documentation (retrieved `2026-12-06`).

---

## 1. Google Gemini (`GEMINI_API_KEY`)

- **Dashboard URLs:**
  - API Keys: <https://aistudio.google.com/apikey>
  - Rate Limits: <https://aistudio.google.com/rate-limit>
  - Spend & Per-Project Cap: <https://aistudio.google.com/spend>
  - Billing & Credits: <https://aistudio.google.com/billing>
- **Models used by MeetIQ:** `gemini-3.6-flash` (transcription, summary, chat, Ask AI, Ask AI title) and `gemini-embedding-001` (embeddings, 768-d).
- **What to check on the dashboard:**
  - Check **Billing Tier** (`Free`, `Tier 1`, `Tier 2`, `Tier 3`) under Projects / Billing (`https://aistudio.google.com/projects` or `https://aistudio.google.com/billing`).
  - Read live model-specific **RPM**, **TPM**, and **RPD** for both `gemini-3.6-flash` and `gemini-embedding-001` on <https://aistudio.google.com/rate-limit> (Google does not publish static RPM/TPM/RPD numbers for those models).
- **Documented steps (`https://aistudio.google.com/docs/api-key`, `/docs/billing`):**
  - **(a) Create a dedicated evaluation key:** Open <https://aistudio.google.com/apikey> -> select or create/import a dedicated Google Cloud project for eval (since rate limits and per-project caps apply at the project level) -> click **Create API key** -> copy and store in `eval/.env.eval` (do **not** paste into chat or git). Note: newly created authorization keys are bound to a service account and restricted to Gemini API by default.
  - **(b) Read current tier and limits:** Open <https://aistudio.google.com/rate-limit> (and check **Tier** on <https://aistudio.google.com/billing>). Record RPM, TPM, and RPD for `gemini-3.6-flash` and `gemini-embedding-001` below.
  - **(c) Set spend cap / budget alert:**
    - Account-level hard monthly cap is preset by tier (Free `N/A`, Tier 1 `$250`, Tier 2 `$2,000`, Tier 3 `$20,000–$100,000`, plus 10-min rolling spend caps `$10` Tier 1 / `$200` Tier 2–3).
    - Per-project monthly cap (experimental, ~10 min processing delay): open <https://aistudio.google.com/spend> -> select your eval project -> **Monthly spend cap** -> **Edit spend cap** -> save your cap. If using Prepay credits, also check <https://aistudio.google.com/billing> and configure or disable **Auto-reload** / set **Monthly Limit**.

| Field | `gemini-3.6-flash` (My Value) | `gemini-embedding-001` (My Value) |
| --- | --- | --- |
| Current tier | | |
| RPM | | |
| TPM | | |
| RPD | | |
| Spend cap in dashboard | | |
| Dedicated eval key created (`yes` / `no`) | | |
| Date checked | | |

---

## 2. Groq (`GROQ_API_KEY`)

- **Dashboard URL:** <https://console.groq.com/> (Docs: <https://console.groq.com/docs/rate-limits>, <https://console.groq.com/docs/spend-limits>)
- **Model used by MeetIQ:** `openai/gpt-oss-120b` (chat, Ask AI, and Ask AI title fallback).
- **Documented tier limits for `openai/gpt-oss-120b`:**
  - **Free tier:** `30` RPM, `1,000` RPD (`1K`), `8,000` TPM (`8K`), `200,000` TPD (`200K`).
  - **Developer tier (base):** `1,000` RPM (`1K`), `500,000` RPD (`500K`), `250,000` TPM (`250K`), no fixed TPD.
  - *(Note: Live 1-call probe on existing `GROQ_API_KEY` observed `x-ratelimit-limit-requests: 1000`, `x-ratelimit-limit-tokens: 8000` — Free Tier.)*
- **What to check & documented steps (`https://console.groq.com/docs/spend-limits`):**
  - **(a) Create a dedicated evaluation key:** Sign in to <https://console.groq.com/> -> navigate to **API Keys** -> click **Create API Key** -> name it (e.g., `meetiq-eval`) -> copy once into `eval/.env.eval`.
  - **(b) Read current tier and limits:** Navigate to **Settings -> Limits** (and **Billing**) in Groq Console to confirm active tier and `openai/gpt-oss-120b` limits (also visible via `x-ratelimit-*` headers).
  - **(c) Set spend cap / budget alert (Paid tier + Org Owner required):** Navigate to **Settings -> Billing -> Limits** -> click **Add Limit** -> enter monthly USD budget (hard stop returning HTTP `400 blocked_api_access` org-wide; updates every 10–15 min) -> add alert thresholds at `50%`, `75%`, `90%` -> click **Save**.

| Field | `openai/gpt-oss-120b` (My Value) |
| --- | --- |
| Current tier | |
| RPM | |
| TPM | |
| RPD | |
| Spend cap in dashboard | |
| Dedicated eval key created (`yes` / `no`) | |
| Date checked | |

---

## 3. Jina AI (`JINA_API_KEY`)

- **Dashboard URLs:**
  - API Dashboard & Key Manager: <https://jina.ai/api-dashboard/key-manager>
  - Rate Limits: <https://jina.ai/api-dashboard/rate-limit/>
  - Embeddings Portal: <https://jina.ai/embeddings/>
- **Model used by MeetIQ:** `jina-embeddings-v3` (embedding & query embedding fallback, `768`-d, max `8K` tokens context).
- **Documented tier limits (`https://api.jina.ai/v1/embeddings`):**
  - Free API key: `100` RPM & `100,000` TPM (`10M` starter token pack).
  - Paid API key (`1B tokens` / `$50.00` USD pack): `500` RPM & `2,000,000` TPM.
  - Premium API key (`11B tokens` / `$500.00` USD pack): `5,000` RPM & `50,000,000` TPM.
- **Documented steps (`https://jina.ai/embeddings/`, `https://jina.ai/api-dashboard/key-manager`):**
  - **(a) Create a dedicated evaluation key:** Open <https://jina.ai/api-dashboard/key-manager> -> log in / generate a dedicated API key -> fund or assign an isolated token pack so its balance acts as a hard cap.
  - **(b) Read current tier and limits:** Inspect the key in the **API Key & Billing** tab on <https://jina.ai/api-dashboard/> (and compare tier against <https://jina.ai/api-dashboard/rate-limit/>).
  - **(c) Set spend cap / budget alert:** Jina uses a **per-key prepaid token wallet** (hard stop at `0` remaining tokens). Ensure **Auto top-up on low token balance** is **OFF** for your eval key so spending cannot exceed its loaded balance.

| Field | `jina-embeddings-v3` (My Value) |
| --- | --- |
| Current tier (`Free` / `Paid` / `Premium`) | |
| RPM | |
| TPM | |
| RPD | `N/A (RPM & TPM enforced)` |
| Spend cap in dashboard (prepaid balance / auto top-up off) | |
| Dedicated eval key created (`yes` / `no`) | |
| Date checked | |

---

## 4. Sarvam AI (`SARVAM_API_KEY`)

- **Dashboard URLs:**
  - Key Management: <https://indus.sarvam.ai/key-management>
  - Rate Limits: <https://indus.sarvam.ai/rate-limits>
  - Billing & Credits: <https://indus.sarvam.ai/billing>
  - Plans: <https://indus.sarvam.ai/pricing/>
- **Models used by MeetIQ:** `saaras:v3` (Batch STT with diarization, up to `2 hours` / file and `20 files` / job) and `sarvam-105b` (transcript summary/analysis, `128K` context, `reasoning_effort=None`).
- **Documented plan limits (`https://docs.sarvam.ai/api/getting-started/pricing#rate-limits`):**
  - **Batch STT (`Speech to Text` Batch):** Pay-as-you-go `20 req/min` (Pro `100`, Growth `500`, Business `700` req/min).
  - **`sarvam-105b`:** Pay-as-you-go `60 req/min` (Pro `200`, Growth `1,000`, Business `2,000` req/min).
- **Documented steps (`https://docs.sarvam.ai/api/getting-started/quickstart`, `/api/platform/billing`):**
  - **(a) Create a dedicated evaluation key:** Visit <https://indus.sarvam.ai/key-management> and create a dedicated key. **Important:** Sarvam bills at the **organisation level** (not workspace or key level). Create/switch to a dedicated **organisation** if you need strict budget isolation from another environment.
  - **(b) Read current tier and limits:** Visit <https://indus.sarvam.ai/rate-limits> to verify your plan (`Pay as you go`, `Pro`, `Growth`, `Business`) and per-API RPM caps.
  - **(c) Set spend cap / budget alert:** Visit <https://indus.sarvam.ai/billing> -> verify prepaid `Credits Left` (requests fail with HTTP `402 insufficient_quota_error` when credits reach `₹0` — hard stop). Keep **Auto-recharge** OFF for strict budget control, or set explicit threshold & top-up rules if desired.

| Field | `saaras:v3` (Batch STT) (My Value) | `sarvam-105b` (My Value) |
| --- | --- | --- |
| Current tier (`Pay as you go` / `Pro` / `Growth` / `Business`) | | |
| RPM | | |
| TPM | `N/A (per-API RPM documented)` | `N/A (per-API RPM documented)` |
| RPD | `N/A (per-API RPM documented)` | `N/A (per-API RPM documented)` |
| Spend cap in dashboard (org credit balance / auto-recharge off) | | |
| Dedicated eval key created (`yes` / `no`) | | |
| Date checked | | |

---

## Before Phase 2

1. **Unblock Windows Time Sync (if `w32time` is still stopped):** Run these exact commands in an **Administrator PowerShell**, then verify `w32tm /query /status`:

```powershell
sc.exe config w32time start= auto
net start w32time
w32tm /resync
```

2. **Populate dedicated evaluation API keys in `eval/.env.eval`** (exact variable names expected by `backend/app/config.py`; **never** commit `eval/.env.eval` or share values):

```dotenv
GEMINI_API_KEY=
GROQ_API_KEY=
JINA_API_KEY=
SARVAM_API_KEY=
```

*(Also retain your existing `EVAL_ACCESS_TOKEN`, `EVAL_USER_ID`, and `EVAL_BASE_URL` entries already present in `eval/.env.eval`, and provision a `pro` test user if needed to clear `preflight.py`'s `test_users_by_plan` check.)*
