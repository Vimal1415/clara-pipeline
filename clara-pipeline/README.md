# Clara Pipeline

Automated pipeline for processing Clara Answers demo calls and onboarding sessions into versioned Retell agent configurations.

## What It Does

```
Demo call transcript/audio
        │
        ▼
  Pipeline A (batch_run.py / n8n)
        │  ├─ Extracts account data (no hallucination, explicit unknowns)
        │  ├─ Generates v1 account_memo.json
        │  ├─ Generates v1 agent_spec.json (with full business hours + after-hours flows)
        │  └─ Opens GitHub issue with open questions
        │
Onboarding call transcript/chat
        │
        ▼
  Pipeline B (batch_run.py / n8n)
        │  ├─ Patches v1 with confirmed onboarding data only
        │  ├─ Generates v2 account_memo.json
        │  ├─ Generates v2 agent_spec.json
        │  └─ Produces changes.json (field-level diff with old/new/reason)
        │
        ▼
  outputs/accounts/{ACCOUNT_ID}/
        ├─ v1/account_memo.json
        ├─ v1/agent_spec.json
        ├─ v2/account_memo.json
        ├─ v2/agent_spec.json
        └─ v2/changes.json
```

## Key Design Principles

| Principle | How it's implemented |
|-----------|----------------------|
| **No hallucination** | Null for anything not stated. `questions_or_unknowns` array in every memo. |
| **No silent assumptions** | All inferences are labelled. TBD fields are explicit. |
| **v1 = demo only** | Pipeline A reads demo sources only. No onboarding data bleeds in. |
| **v2 = confirmed updates** | Pipeline B patches only confirmed fields. Unchanged v1 fields are preserved. |
| **Idempotent** | Account IDs derived deterministically. Re-running overwrites, never duplicates. |
| **Batch-capable** | Processes all accounts in input folders in one run. |
| **Graceful degradation** | Large audio files → pipeline flags as `pending_from_audio`, continues with text sources. |
| **Logged** | Every run writes a timestamped log to `/logs/`. |
| **Reproducible** | Docker Compose provided. All config via environment variables. |

## Repository Structure

```
clara-pipeline/
├── README.md
├── docker-compose.yml
├── .env.example
├── workflows/
│   └── clara_pipeline_n8n.json      # n8n workflow (import directly)
├── scripts/
│   └── batch_run.py                 # Python batch runner
├── inputs/
│   ├── demo/                        # Drop demo transcripts/audio here
│   └── onboarding/                  # Drop onboarding transcripts/audio/chat here
├── outputs/
│   └── accounts/
│       └── BEN001/
│           ├── v1/
│           │   ├── account_memo.json
│           │   └── agent_spec.json
│           └── v2/
│               ├── account_memo.json
│               ├── agent_spec.json
│               └── changes.json
└── logs/                            # Auto-generated run logs
```

## Quick Start

### Option 1 — Python script (simplest)

```bash
# Install dependencies
pip install anthropic openai-whisper

# Set your API key
export ANTHROPIC_API_KEY=sk-ant-...

# Drop your files into inputs/demo/ and inputs/onboarding/

# Run both pipelines
python scripts/batch_run.py --type all

# Or run individually
python scripts/batch_run.py --type demo
python scripts/batch_run.py --type onboarding

# Or run for a specific account
python scripts/batch_run.py --type onboarding --account BEN001
```

### Option 2 — n8n (recommended for production)

```bash
# Copy environment file and fill in your values
cp .env.example .env

# Start n8n
docker compose up -d

# Open n8n at http://localhost:5678
# Import workflows/clara_pipeline_n8n.json
# Set credentials: Anthropic API key, GitHub OAuth
# Activate both workflows
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | — | Required. Claude API key. |
| `INPUT_DIR` | `./inputs` | Root input directory. |
| `OUTPUT_DIR` | `./outputs/accounts` | Root output directory. |
| `LOG_DIR` | `./logs` | Log file directory. |
| `WHISPER_MODEL` | `base` | Whisper model size (`base`, `small`, `medium`). |
| `MAX_AUDIO_MB` | `100` | Audio files larger than this are flagged as pending instead of failing. |
| `GITHUB_OWNER` | — | GitHub username/org for issue creation (n8n only). |
| `GITHUB_REPO` | — | GitHub repo name for issue creation (n8n only). |

## Handling Large Audio Files

The pipeline never hard-fails on large audio. If an audio file exceeds `MAX_AUDIO_MB`:

1. Pipeline logs a warning and skips local transcription
2. Falls back to any available text files (chat logs, companion `.txt`)
3. Extracts all confirmable fields from text sources
4. Flags remaining fields in `pending_from_audio` in the changelog
5. Sets `pipeline_run_status: PARTIAL` in `_pipeline_meta`
6. Continues to produce a valid (partial) output

To complete the run when transcript becomes available:
```bash
python scripts/batch_run.py --type onboarding --account BEN001
```
The pipeline is **idempotent** — it will apply remaining changes cleanly without duplicating existing data.

## Sample Output: BEN001 (Ben's Electric Solutions)

**Demo call:** 2026-01-08 · Clara demo for Bens electrical solutions team.mp4  
**Onboarding:** 2026-01-09 · chat.txt (audio pending transcript)  
**Plan:** Starter · $249/mo · 500 min · 3 months · Price locked 12 months  
**CRM:** Jobber (integration coming soon)

**v1 → v2 changes (7 fields updated):**
- `contact_phone`: null → 403-870-8494
- `timezone`: null → MST (America/Edmonton)
- `secondary_email`: null → gm_pressurewash@yahoo.ca (flagged for clarification)
- `emergency_routing_rules.primary_phone`: null → 403-870-8494
- `emergency_routing_rules.after_hours_emergency_handling`: updated with concrete number
- `call_transfer_protocol.transfer_to`: TBD → 403-870-8494
- `system_prompt timezone reference`: added MST

**Still open (pending onboarding audio):**
- Business days and closing time
- Transfer timeout and retry count
- Trusted bypass number list
- Greg (ops manager) contact details

## Zero-Cost Stack

| Component | Tool | Cost |
|-----------|------|------|
| Workflow orchestration | n8n (self-hosted Docker) | Free |
| LLM extraction | Claude API (claude-sonnet-4-5) | ~$0.01–0.05/account |
| Audio transcription | Whisper (local) | Free |
| File storage | Local filesystem / GitHub | Free |
| Issue tracking | GitHub Issues | Free |

Total cost per account: **< $0.10 at low volume**. Swap Claude for local Ollama to reach $0.

## Adding a New Account

1. Drop demo transcript or audio into `inputs/demo/`
2. Run `python scripts/batch_run.py --type demo`
3. After onboarding call, drop chat log or transcript into `inputs/onboarding/`
4. Run `python scripts/batch_run.py --type onboarding`
5. Find all outputs in `outputs/accounts/{ACCOUNT_ID}/`

---

*Built for the Clara AI internship assignment. Designed as a small internal product, not a one-off script.*
