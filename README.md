# xai-register

Register xAI / Grok accounts via API (no full SPA drive), mint Cloudflare Turnstile with an interactive rebrowser widget under Xvfb, verify the Grok CLI token, then inject into **etteum-pool** and/or **9router**.

## Flow

1. Create temp email (cf-temp-email worker)
2. Send + wait + verify OTP (gRPC-Web)
3. Concurrent prep:
   - OTP path
   - password validate
   - Turnstile mint for sign-up
   - Turnstile mint for sign-in
4. `POST /sign-up` (JSON + turnstile/castle tokens)
5. OAuth device flow (auto sign-in + approve)
6. Verify access token against Grok CLI proxy (`/v1/models`, optional chat probe)
7. Inject (fail-closed: only if verify OK)
   - **etteum-pool** — refresh token API
   - **9router** — SQLite `providerConnections` row (`provider=grok-cli`, `authType=oauth`)

## Requirements

| Component | Notes |
|-----------|--------|
| Python 3.11+ | stdlib only for the register script |
| [bun](https://bun.sh) | Turnstile solver runtime |
| Google Chrome ~150 | used by rebrowser solver |
| Xvfb | headed Chrome on headless servers (`apt install xvfb`) |
| cf-temp-email | temp inbox + OTP |

Optional inject backends:

- etteum-pool API (`ETTEUM_URL` + `ETTEUM_KEY`)
- 9router DB (default `~/.9router/db/data.sqlite`)

## Setup

```bash
# 1) unpack / enter project
cd xai-register

# 2) config
cp .env.example .env
# edit .env — never commit real secrets

# 3) turnstile solver deps
cd turnstile_rebrowser
bun install
cd ..
```

### `.env`

```bash
# cf-temp-email worker
CF_API_BASE=https://your-worker.example
CF_DOMAIN=example.com
CF_PASSWORD=

# Etteum-pool (optional)
ETTEUM_URL=https://etteum.example
ETTEUM_KEY=REDACTED

# 9router SQLite inject (optional)
NINEROUTER_DB=~/.9router/db/data.sqlite
NINEROUTER_ENABLED=1

# Optional Chrome path for rebrowser
# CHROME_PATH=/usr/bin/google-chrome-stable
```

## Usage

```bash
# single account (inject etteum + 9router by default)
python3 register.py

# N accounts, concurrent workers
python3 register.py -n 5 -j 2

# inject targets
python3 register.py -n 1 --inject both      # default
python3 register.py -n 1 --inject 9router
python3 register.py -n 1 --inject etteum
python3 register.py -n 1 --inject none

# skip chat probe (models only)
python3 register.py -n 1 --skip-chat-probe

# castle token from browser HAR (if required by anti-fraud)
python3 register.py -c "IBYIll|..."

# custom output
python3 register.py -n 3 -o output/batch1.json

# re-auth existing account only
python3 register.py --oauth-only 'email@example.com:Password123!'
```

### CLI flags

| Flag | Default | Description |
|------|---------|-------------|
| `-n` / `--count` | `1` | number of accounts |
| `-j` / `--jobs` | `1` | concurrent account workers |
| `--inject` | `both` | `both` \| `etteum` \| `9router` \| `none` (or comma list) |
| `--skip-etteum` | off | drop etteum from inject set |
| `--skip-9router` | off | drop 9router from inject set |
| `--skip-chat-probe` | off | only verify `GET /v1/models` |
| `-c` / `--castle-token` | | Castle request token |
| `-o` / `--output` | `results.json` | results path |
| `--oauth-only` | | `email:password` re-auth path |

### Jobs sizing (rough)

Per account peaks at **2 Chrome** processes during concurrent Turnstile mint (~1.5–1.6 GiB). On a ~16 GiB host with other services running, prefer:

- `-j 2` safe default  
- `-j 3` if free RAM is healthy  
- avoid high `-j` if swap is already heavy  

## Turnstile solver

Path: `turnstile_rebrowser/`

- **rebrowser-puppeteer-core** + **ghost-cursor** + **Xvfb**
- Interactive widget (`size: normal`) with checkbox click loop
- Origin route-fulfill to mint token for a real `sitekey` + `url`

Direct mint:

```bash
cd turnstile_rebrowser
bun solve.ts \
  --sitekey 0x4AAAAAAAhr9JGVDZbrZOo0 \
  --url https://accounts.x.ai/sign-up \
  --json
```

## Inject targets

### etteum-pool

`POST {ETTEUM_URL}/api/accounts/grok-refresh-token` with `Authorization: Bearer {ETTEUM_KEY}` and body `{"tokens":[refresh_token]}`.

### 9router

Inserts/updates SQLite table `providerConnections`:

| Column | Value |
|--------|--------|
| `provider` | `grok-cli` |
| `authType` | `oauth` |
| `email` / `name` | account email |
| `priority` | `max(existing)+1` (or keep on update) |
| `isActive` | `1` |
| `data` | JSON OAuth blob (access/refresh/expires/scope + `providerSpecificData`) |

Dedupes by **email** or **refreshToken** → update in place.

Default DB: `~/.9router/db/data.sqlite`  
Override: `NINEROUTER_DB`  
Disable: `NINEROUTER_ENABLED=0`

## Layout

```text
xai-register/
├── register.py              # main CLI
├── turnstile_rebrowser/     # interactive Turnstile mint
│   ├── solve.ts
│   ├── package.json
│   └── lib/
│       ├── br.ts            # chrome + Xvfb + ghost-cursor
│       ├── turnstile.ts     # route-fulfill mint page
│       └── js/api.js        # optional local api.js (off by default)
├── .env.example
├── README.md
├── CLAUDE.md / AGENTS.md
└── results.json             # written at runtime (gitignored ideally)
```

## Output

`results.json` is a JSON array. Public fields include email/password, token presence, inject flags, and errors. Tokens may be present for downstream tooling — treat the file as **secret**.

## Troubleshooting

| Symptom | Check |
|---------|--------|
| `403` on temp email create | worker needs `Content-Type: application/json` + body |
| OTP timeout | Email Routing / catch-all for `CF_DOMAIN` |
| Turnstile rebrowser fail | `bun install`, Chrome path, Xvfb installed, display free |
| Token verify fail | account/signup incomplete, or CLI proxy rejected token |
| etteum inject fail | `ETTEUM_URL` / `ETTEUM_KEY`, API reachable |
| 9router inject fail | DB path exists + writable; `providerConnections` schema present |
| OAuth `rate_limited` | lower `-j`, backoff between batches |

## Security

- Never commit `.env`, `results.json`, or live tokens
- Prefer `.env.example` with redacted placeholders only
- 9router DB and etteum keys are high-value secrets — restrict filesystem/API access

## License / use

For authorized automation against accounts and infrastructure you control. Respect provider ToS and local law.
