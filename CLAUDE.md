# AGENTS.md

## Overview

xAI / Grok account registration via API. Uses gRPC-Web for email validation + sign-up, cf-temp-email for OTP, rebrowser interactive Turnstile mint, and optional etteum-pool injection.

Stack: Python 3.11+ stdlib; Turnstile via `turnstile_rebrowser/` (bun + rebrowser-puppeteer + ghost-cursor + Xvfb + Chrome ~150).

## Commands

```bash
# Run single account
python3 register.py

# Run N accounts (sequential accounts)
python3 register.py -n 5

# Run N accounts with concurrent workers
python3 register.py -n 5 -j 3

# Inject targets after verify: both|etteum|9router|none
python3 register.py -n 1 --inject both
python3 register.py -n 1 --inject 9router
python3 register.py -n 1 --inject etteum

# With castle token (from browser HAR)
python3 register.py -c "IBYIll|UwnPCzA2..."

# Custom output path
python3 register.py -n 3 -o output/batch1.json

# Direct turnstile mint
cd turnstile_rebrowser && bun solve.ts \
  --sitekey 0x4AAAAAAAhr9JGVDZbrZOo0 \
  --url https://accounts.x.ai/sign-up --json
```

Per-account concurrency (automatic): after email create, OTP path, password
validate, and signup/signin Turnstile mints run in parallel.

## Conventions

- All config via `.env` file or env vars (no hardcoded secrets)
- gRPC-Web binary framing: 1 byte flags + 4 bytes BE length + protobuf message
- Temp email domain: `example.com` (catch-all via Cloudflare Email Routing)
- OTP extraction: regex on email Subject line (`SpaceXAI confirmation code: XXX-XXX`)
- Results saved as JSON array
- Turnstile only via rebrowser interactive widget under Xvfb

## Boundaries

- **NEVER** commit `.env` files or credentials
- **NEVER** hardcode API keys, tokens, or passwords in source code
- Castle token is optional but may be required by xAI anti-fraud

## Dependencies

- Python stdlib (`urllib`, manual protobuf)
- `bun` + `turnstile_rebrowser/` (`bun install` once)
- Google Chrome ~150, `xvfb`

## Config

| Variable | Description | Required |
|----------|-------------|----------|
| `CF_API_BASE` | cf-temp-email worker URL | Yes |
| `CF_DOMAIN` | Email domain | Yes (default: example.com) |
| `UC_CHROME_PATH` / `CHROME_PATH` | Override Chrome binary path | No |
| `ETTEUM_URL` | etteum-pool API URL | No |
| `ETTEUM_KEY` | etteum-pool API key | No |
| `NINEROUTER_DB` | path to 9router sqlite (default `~/.9router/db/data.sqlite`) | No |
| `NINEROUTER_ENABLED` | `1`/`0` toggle 9router inject (default 1) | No |

## Error Handling

- gRPC errors: decoded from protobuf response, printed to stdout
- OTP timeout: 120s default
- Turnstile rebrowser: ~90s timeout, raises on failure
- HTTP errors: caught and logged, account marked as failed in results

## Troubleshooting

1. **403 on /api/new_address** — cf-temp-email needs `Content-Type: application/json` with `{}` body
2. **OTP not received** — check cf-temp-email domain routing, verify Email Routing catch-all is active
3. **Turnstile rebrowser failed** — `cd turnstile_rebrowser && bun install`; need Chrome + Xvfb + bun
4. **Castle token rejected** — xAI may require valid Castle.io token; extract from browser HAR capture
5. **OAuth device flow timeout** — SSO cookie may be expired; account signup may have failed silently
