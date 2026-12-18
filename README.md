<div align="center">

<img src=".github/logo.svg" width="88" height="88" alt="Vettly logo">

# Vettly

Interview prep and a live practice copilot for students in any field.

**Live:** https://vettly.80-225-226-224.sslip.io

[![CI](https://github.com/SHAILESH-RS-UPADHYAY/vettly/actions/workflows/ci.yml/badge.svg)](https://github.com/SHAILESH-RS-UPADHYAY/vettly/actions/workflows/ci.yml)

</div>

Vettly reads what you give it (your field and role, and if you have them a resume, a job post, GitHub repos and a take-home assignment) and writes interview questions with model answers in your own voice. It is meant for nursing, MBA, law, design and teaching students as much as for engineers. A field and a role are enough to start.

## What it does

| Part | What it does |
|---|---|
| Daybook | Your day on one page: the next useful step, your streak and today's Bento. |
| Prep Studio | Question categories for your field, and questions with model answers you can refine. |
| Brain Bento | Short built-in lessons grouped in field packs, plus topics you add yourself. |
| Live Copilot | A practice chat with chapters, an archive and answers streamed word by word. |
| Mentor | A tutor that can see your Prep Studio questions and your Copilot chat. |
| The Attic | Deleted chapters and sessions wait here until you restore them. |
| Atelier | Themes, page looks, which tabs show, and keyboard shortcuts (Ctrl K / ⌘K). |
| Key Ring | Save your own Gemini, Groq, Claude, OpenAI or OpenAI-compatible key. |
| Passport | Your account: export your data or delete it. |

## Screenshots

<!-- When the six files in docs/images/ exist (see docs/images/README.md), delete this comment line, the closing
one below, and the "coming soon" line.
| | |
|---|---|
| ![Daybook](docs/images/daybook.png) | ![Prep Studio](docs/images/prep-studio.png) |
| Daybook | Prep Studio |
| ![Live Copilot](docs/images/copilot.png) | ![Mentor](docs/images/mentor.png) |
| Live Copilot | Mentor |
| ![Key Ring](docs/images/key-ring.png) | ![Sign in](docs/images/sign-in.png) |
| Key Ring | Sign in |
-->
Screenshots are coming soon.

## Architecture

```mermaid
flowchart LR
    B[Browser<br/>web/ HTML, CSS, JS] -->|HTTPS| C[Caddy<br/>TLS, headers, cache]
    C --> U[uvicorn + FastAPI<br/>127.0.0.1:8001, pm2]
    subgraph Oracle server
        C
        U
    end
    B -.->|sign in| K[Clerk]
    U -->|verify session token| K
    U -->|user_docs table| N[(Neon Postgres)]
    U -->|answers| G[Gemini]
    U -.->|when Gemini fails| R[Groq, then Claude, then OpenAI]
```

The backend serves the web app and the API from one process. Each user's data is one row per document in a single `user_docs` table. AI calls go to Gemini first and fall back to Groq, then Claude, then OpenAI, using whichever keys are set.

## Tech stack

| Layer | Tools |
|---|---|
| Frontend | Plain HTML, CSS and JavaScript (no build step); GSAP, marked and DOMPurify pinned in `web/vendor/` |
| Backend | Python 3.12, FastAPI, uvicorn |
| AI | Gemini, Groq, Anthropic Claude, OpenAI (any one key is enough) |
| Sign-in | Clerk (session tokens checked with PyJWT) |
| Database | Neon Postgres via psycopg; JSON files when run locally without a database |
| Hosting | Oracle Cloud Ubuntu server, pm2, Caddy, sslip.io hostname |
| Checks | GitHub Actions: ruff and the test suite |

## Run it locally

Locally Vettly is single-user: no sign-in, and your data stays in `backend/context_store/`.

1. Install Python 3.12 and the packages:
   ```bash
   pip install -r backend/requirements.txt
   ```
2. Copy the settings file and add one AI key:
   ```bash
   cp backend/.env.example backend/.env
   ```
3. Start it:
   ```bash
   cd backend
   python main.py
   ```
   It opens http://127.0.0.1:8766. On Windows you can double-click `scripts/start_vettly.bat` instead.

### Settings

All settings live in `backend/.env` locally and in `.env.production` on the server. Both files are gitignored.

| Name | What it is for | Needed |
|---|---|---|
| `GEMINI_API_KEY` | Google Gemini, free tier. Several keys can be comma separated | At least one AI key |
| `GROQ_API_KEY` | Groq, free tier. Several keys can be comma separated | At least one AI key |
| `ANTHROPIC_API_KEY` | Claude, paid | Optional |
| `OPENAI_API_KEY` | OpenAI, paid | Optional |
| `GITHUB_TOKEN` | Raises the GitHub rate limit when reading repos | Optional |
| `CLERK_PUBLISHABLE_KEY` | Turns on sign-in with Clerk | Hosted |
| `CLERK_AUTHORIZED_PARTIES` | Sites allowed to sign in, comma separated | Hosted |
| `DATABASE_URL` | Postgres connection string | Hosted |
| `ALLOWED_ORIGINS` | Sites allowed to call the API (CORS) | Hosted |
| `KEY_ENCRYPTION_SECRET` | Encrypts the AI keys users save for themselves | Hosted |
| `HOSTED` | `1`, `true` or `yes`: refuse requests when sign-in is not set up | Hosted |
| `FREE_DAILY_AI` | Free AI answers per user per day (default 25) | Optional |
| `GLOBAL_DAILY_AI` | Free AI answers for everyone per day (default 2000) | Optional |
| `HOST`, `PORT`, `AUTO_OPEN_BROWSER`, `RELOAD` | Local server options | Optional |
| `GEMINI_MODEL`, `GROQ_MODEL`, `ANTHROPIC_MODEL`, `OPENAI_MODEL` | Override the default models | Optional |

`backend/.env.example` and `.env.production.example` list every name with a short note.

## Deploy on the server

The live site runs on an Oracle Cloud Ubuntu server: Caddy takes HTTPS on the sslip.io hostname and passes requests to uvicorn on `127.0.0.1:8001`, which pm2 keeps running. The database is Neon, off the server.

First setup, step by step, is in [deploy/README.md](deploy/README.md). In short:

```bash
git clone https://github.com/SHAILESH-RS-UPADHYAY/vettly.git ~/apps/vettly
cd ~/apps/vettly
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.production.example .env.production && chmod 600 .env.production   # then fill it in
pm2 start deploy/ecosystem.config.cjs && pm2 save
```

Then add `deploy/Caddyfile.vettly` to Caddy, run `caddy validate`, and reload only if it passes.

### Deployment

Every push to `main` deploys by itself through [.github/workflows/deploy.yml](.github/workflows/deploy.yml). It runs ruff and the tests, then connects to the server over SSH and runs [deploy/deploy.sh](deploy/deploy.sh). That script pulls with `--ff-only`, installs the packages into `.venv`, restarts the pm2 app `vettly` and checks `/healthz`, so the deploy fails if the app doesn't come back. Only one deploy runs at a time. You can also start it from the Actions tab (Run workflow), or on the server with:

```bash
bash ~/apps/vettly/deploy/deploy.sh
```

The workflow needs four repository secrets: `SSH_HOST`, `SSH_USER`, `SSH_PRIVATE_KEY` (a key used only for deploys) and `SSH_KNOWN_HOSTS` (the server's host key, so the host check stays on).

## Project structure

```text
vettly/
├── web/                     The app: index.html, privacy.html, terms.html
│   ├── css/                 One stylesheet per part (tokens.css holds colours and type)
│   ├── js/                  One script per part (auth.js, dashboard.js, mentor.js ...)
│   ├── img/                 Images and the social preview
│   ├── icons/               App and browser icons
│   └── vendor/              Pinned third-party scripts
├── backend/                 FastAPI server
│   ├── main.py              App setup, sign-in middleware, static files
│   ├── routers/             API routes: account, context, prep, bento, copilot, mentor, history
│   ├── ai/                  Prompts, question and answer writing, the provider router
│   ├── context/             Resume and GitHub readers, the question cache
│   ├── config.py            Settings
│   ├── users.py             Clerk token check
│   ├── allowance.py         Daily free answers and users' own encrypted keys
│   ├── docstore.py          Storage: Postgres, SQLite or JSON files
│   ├── tests/               The test suite
│   └── context_store/       Local data (gitignored except the example)
├── deploy/                  pm2, Caddy and update script for the server
├── scripts/                 Windows start/stop, data import and database copy tools
├── .github/workflows/       CI
└── requirements.txt         Python packages
```

## Tests

```bash
cd backend
python -m tests
```

Each file in `backend/tests/` runs on its own against a throwaway database. The checks cover: users never see each other's data, bad tokens are refused, the daily allowance and key pool, saved keys, the HOSTED guard, and one slow request not holding up the rest. CI runs ruff and these tests on every push.

## Security

- With `HOSTED` set and no Clerk key, every data route answers 503, so a public server never falls back to one shared profile.
- Every data route needs a valid Clerk session token whose `azp` is in `CLERK_AUTHORIZED_PARTIES`.
- Keys users save for themselves are encrypted with Fernet, using a key derived from `KEY_ENCRYPTION_SECRET`. If that secret changes, old keys can't be read and the Key Ring asks for them again.
- Responses send `nosniff`, `X-Frame-Options: DENY` and a strict referrer policy; personal data is sent with `Cache-Control: no-store`.

To report a problem, see [SECURITY.md](SECURITY.md).

## Roadmap

- Own domain in place of the sslip.io hostname
- Clerk production instance

## License

[MIT](LICENSE)
