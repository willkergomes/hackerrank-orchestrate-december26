# Token Usage and Cost Report (scored split)

Computed directly by aggregating every recorded LLM call across saved per-case traces.

## Overall Summary

- **Requests in Run**: 500 (traces found: 500)
- **Degraded / Fallback Cases**: 0
- **Total Model Calls**: 1003
- **Total Input Tokens**: 2,361,120 (cached: 95,547)
- **Total Output Tokens**: 223,907 (thinking: 0)
- **Total Tokens**: 2,585,027
- **Average Tokens per Request**: 5,170.1
- **Estimated Total Cost (USD)**: $0.159601
- **Estimated Cost per Request (USD)**: $0.000319

## Per-Model Breakdown

| Provider | Model | Calls | Repair Calls | Judge Calls | Batch Calls | Input Tokens | Cached Input Tokens | Output Tokens | Thinking Tokens | Total Tokens | Estimated Cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Google Gemini | `gemini-3.5-flash-lite` | 1003 | 3 | 500 | 1000 | 2,361,120 | 95,547 | 223,907 | 0 | 2,585,027 | $0.159601 |

## Key Tier Routing Breakdown

| Key Tier | Calls | Total Tokens | Estimated Cost (USD) |
| --- | ---: | ---: | ---: |
| `free` | 3 | 2,787 | $0.000694 |
| `paid` | 1000 | 2,582,240 | $0.158908 |

## Pricing Table Used (USD per 1M tokens, Batch API = 0.5x)

| Model | Standard Input | Cached Input | Output (+ Thinking) |
| --- | ---: | ---: | ---: |
| `gemini-2.5-flash` | $0.3000 | $0.0750 | $2.5000 |
| `gemini-3.5-flash-lite` | $0.1000 | $0.0250 | $0.4000 |
| `gemini-3.8-flash` | $0.1500 | $0.0375 | $0.6000 |
| `gemini-4-hydrogen` | $0.3000 | $0.0750 | $2.5000 |
| `gemini-4-neon` | $1.2500 | $0.3125 | $10.0000 |
