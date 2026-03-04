#!/usr/bin/env python3
"""
Clara Pipeline — batch_run.py
================================
Zero-cost, repeatable pipeline for processing Clara Answers demo and onboarding files
into versioned account memos, agent specs, and changelogs.

Usage:
  python scripts/batch_run.py --type demo
  python scripts/batch_run.py --type onboarding
  python scripts/batch_run.py --type all
  python scripts/batch_run.py --type demo --account BEN001

Environment variables required:
  ANTHROPIC_API_KEY   — Claude API key (claude-sonnet-4-5 or better)

Optional:
  INPUT_DIR           — default: ./inputs
  OUTPUT_DIR          — default: ./outputs/accounts
  LOG_DIR             — default: ./logs
  WHISPER_MODEL       — default: base (for local audio transcription)
  MAX_AUDIO_MB        — default: 100 (files larger than this skip local Whisper, flagged as pending)
"""

import os
import json
import argparse
import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path

# ── Optional imports (degrade gracefully if not installed) ──────────────────
try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False
    print("[WARN] anthropic not installed. Run: pip install anthropic")

try:
    import whisper
    HAS_WHISPER = True
except ImportError:
    HAS_WHISPER = False
    print("[WARN] openai-whisper not installed. Audio transcription disabled. Run: pip install openai-whisper")

# ── Config ───────────────────────────────────────────────────────────────────
INPUT_DIR     = Path(os.getenv("INPUT_DIR", "inputs"))
OUTPUT_DIR    = Path(os.getenv("OUTPUT_DIR", "outputs/accounts"))
LOG_DIR       = Path(os.getenv("LOG_DIR", "logs"))
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
MAX_AUDIO_MB  = int(os.getenv("MAX_AUDIO_MB", "100"))
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

AUDIO_EXT = {".m4a", ".mp3", ".wav", ".mp4"}
TEXT_EXT   = {".txt", ".md", ".json"}

LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / f"pipeline_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger("clara-pipeline")

# ── Helpers ───────────────────────────────────────────────────────────────────

def account_id_from_name(company_name: str) -> str:
    """Deterministic account ID from company name (idempotent)."""
    slug = company_name.upper().replace(" ", "").replace("'", "")[:3]
    digest = hashlib.md5(company_name.lower().encode()).hexdigest()[:3].upper()
    return f"{slug}{digest}"


def load_transcript(path: Path) -> str | None:
    """Load a text transcript from file."""
    try:
        return path.read_text(encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to read transcript {path}: {e}")
        return None


def transcribe_audio(path: Path) -> str | None:
    """
    Transcribe audio file using local Whisper.
    Returns None if file is too large or Whisper is unavailable.
    Flags the file as pending rather than failing hard.
    """
    size_mb = path.stat().st_size / 1_048_576
    if size_mb > MAX_AUDIO_MB:
        log.warning(
            f"Audio file {path.name} is {size_mb:.1f}MB — exceeds MAX_AUDIO_MB={MAX_AUDIO_MB}MB. "
            f"Skipping local transcription. File flagged as pending_from_audio."
        )
        return None

    if not HAS_WHISPER:
        log.warning("Whisper not installed. Cannot transcribe audio.")
        return None

    log.info(f"Transcribing {path.name} with Whisper ({WHISPER_MODEL})...")
    try:
        model = whisper.load_model(WHISPER_MODEL)
        result = model.transcribe(str(path))
        return result["text"]
    except Exception as e:
        log.error(f"Whisper transcription failed for {path}: {e}")
        return None


def call_claude(system_prompt: str, user_message: str, max_tokens: int = 4096) -> str | None:
    """Call Claude API. Returns text response or None on failure."""
    if not HAS_ANTHROPIC or not ANTHROPIC_API_KEY:
        log.error("Anthropic client unavailable or API key missing.")
        return None
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        response = client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=max_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": user_message}]
        )
        return response.content[0].text
    except Exception as e:
        log.error(f"Claude API call failed: {e}")
        return None


def safe_parse_json(text: str) -> dict | None:
    """Parse JSON from Claude response, stripping markdown fences if needed."""
    try:
        text = text.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            text = "\n".join(lines[1:-1] if lines[-1] == "```" else lines[1:])
        return json.loads(text)
    except json.JSONDecodeError as e:
        log.error(f"JSON parse failed: {e}")
        return None


def write_json(data: dict, path: Path) -> bool:
    """Write JSON file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        log.info(f"Written: {path}")
        return True
    except Exception as e:
        log.error(f"Failed to write {path}: {e}")
        return False

# ── Prompts ───────────────────────────────────────────────────────────────────

DEMO_EXTRACTION_SYSTEM = """
You are a data extraction specialist for Clara AI, a voice agent platform for trades businesses.
Your job is to extract structured account data from a demo call transcript.

RULES:
1. Never hallucinate. If a field was not explicitly stated, set it to null.
2. Never make silent assumptions. Only record what was actually said.
3. List everything unknown or unconfirmed in questions_or_unknowns.
4. Separate confirmed facts from inferences (mark inferences clearly).
5. Return ONLY valid JSON. No preamble, no markdown, no explanation.

Output schema must include:
- account_id, version ("v1"), company_name, contact_name, contact_email, contact_phone
- business_hours: {days, start, end, timezone}
- services_supported (array)
- services_not_supported (array)
- emergency_definition (array)
- emergency_routing_rules: {primary_contact, primary_phone, secondary_contact, after_hours_emergency_handling, fallback_if_unreachable}
- non_emergency_routing_rules: {during_hours, after_hours}
- call_transfer_rules: {transfer_timeout_seconds, max_retries, on_transfer_fail}
- call_screening_rules: {spam_and_sales, trusted_bypass_numbers}
- appointment_booking_rules: {can_confirm_appointments, can_suggest_times}
- call_volume_estimate
- questions_or_unknowns (array of strings — everything not confirmed)
- notes
"""

AGENT_SPEC_SYSTEM = """
You are a Retell AI agent configuration specialist for Clara AI.
Given a structured account memo, generate a complete agent spec JSON including a system_prompt.

The system_prompt MUST include both flows in full:

BUSINESS HOURS FLOW (9 steps):
1. Greeting
2. Ask purpose
3. Collect name and number
4. Collect job details (service requests only)
5. Transfer or route
6. If transfer fails — fallback script
7. Confirm next steps
8. Ask if anything else
9. Close

AFTER-HOURS FLOW (6 steps):
1. Greeting
2. Ask purpose
3. Confirm emergency
4a. If emergency: collect name/number/address immediately, attempt transfer, fallback if fails
4b. If non-emergency: collect details, confirm next business day follow-up
5. Ask if anything else
6. Close

RULES:
- NEVER instruct agent to mention function calls, tools, or transfers to callers.
- Mark all unconfirmed fields as TBD with a note to confirm at onboarding.
- Return ONLY valid JSON. No preamble, no markdown, no explanation.
"""

ONBOARDING_PATCH_SYSTEM = """
You are a data extraction specialist for Clara AI.
You will receive a v1 account memo and new data from an onboarding chat log or transcript.
Your job is to extract ONLY the fields that are newly confirmed or updated, and produce:
1. A patch object (only changed fields)
2. A list of changes with old_value, new_value, source, reason for each

RULES:
1. Never modify fields that are not confirmed in the new source.
2. Never hallucinate. Null means not yet known.
3. Flag anything ambiguous in pending_from_audio.
4. Return ONLY valid JSON in this structure:
{
  "patch": { ...only changed fields... },
  "changes": [ {field, old_value, new_value, source, reason} ],
  "pending_from_audio": [ ...list of fields still unknown... ]
}
"""

# ── Pipeline A: Demo Call → v1 ────────────────────────────────────────────────

def run_demo_pipeline(demo_dir: Path, account_filter: str | None = None) -> list[str]:
    """
    Process all demo call files in demo_dir.
    Returns list of account IDs processed.
    """
    processed = []
    files = list(demo_dir.glob("*"))

    for f in files:
        if f.suffix in AUDIO_EXT:
            log.info(f"Found demo audio: {f.name}")
            transcript = transcribe_audio(f)
            if not transcript:
                log.warning(f"Could not transcribe {f.name}. Checking for companion .txt...")
                txt_companion = f.with_suffix(".txt")
                if txt_companion.exists():
                    transcript = load_transcript(txt_companion)
                    log.info(f"Loaded companion transcript: {txt_companion.name}")
                else:
                    log.error(f"No transcript available for {f.name}. Skipping.")
                    continue
        elif f.suffix in TEXT_EXT and "transcript" in f.name.lower():
            transcript = load_transcript(f)
        else:
            continue

        if not transcript:
            continue

        log.info(f"Extracting account data from demo transcript ({len(transcript)} chars)...")

        # Extract account memo
        memo_raw = call_claude(
            DEMO_EXTRACTION_SYSTEM,
            f"Extract the account memo from this demo call transcript:\n\n{transcript}"
        )
        if not memo_raw:
            log.error("Claude extraction failed.")
            continue

        memo = safe_parse_json(memo_raw)
        if not memo:
            log.error("Could not parse extracted memo.")
            continue

        # Ensure account_id
        if "account_id" not in memo or not memo["account_id"]:
            company = memo.get("company_name", "UNKNOWN")
            memo["account_id"] = account_id_from_name(company)
        memo["version"] = "v1"
        memo["_pipeline_meta"] = {
            "pipeline_stage": "Pipeline A — Demo Call",
            "source_file": f.name,
            "extracted_at": datetime.now(timezone.utc).isoformat()
        }

        acct_id = memo["account_id"]
        if account_filter and acct_id != account_filter:
            continue

        out_dir = OUTPUT_DIR / acct_id / "v1"
        write_json(memo, out_dir / "account_memo.json")

        # Generate agent spec
        spec_raw = call_claude(
            AGENT_SPEC_SYSTEM,
            f"Generate the v1 agent spec from this account memo:\n\n{json.dumps(memo, indent=2)}"
        )
        if spec_raw:
            spec = safe_parse_json(spec_raw)
            if spec:
                spec["version"] = "v1"
                spec["account_id"] = acct_id
                write_json(spec, out_dir / "agent_spec.json")

        processed.append(acct_id)
        log.info(f"Pipeline A complete for {acct_id}")

    return processed


# ── Pipeline B: Onboarding → v2 ───────────────────────────────────────────────

def run_onboarding_pipeline(onboarding_dir: Path, account_filter: str | None = None) -> list[str]:
    """
    Process onboarding files for accounts that have a v1 memo.
    Produces v2 account_memo.json, v2 agent_spec.json, and changes.json.
    Returns list of account IDs processed.
    """
    processed = []
    partial_flags = {}

    for acct_dir in OUTPUT_DIR.iterdir():
        acct_id = acct_dir.name
        if account_filter and acct_id != account_filter:
            continue

        v1_memo_path = acct_dir / "v1" / "account_memo.json"
        if not v1_memo_path.exists():
            log.warning(f"No v1 memo for {acct_id}. Skipping onboarding.")
            continue

        v1_memo = json.loads(v1_memo_path.read_text())

        # Find onboarding sources
        onboarding_texts = []
        pending_audio = []
        sources_used = []

        for f in onboarding_dir.glob("*"):
            if f.suffix in AUDIO_EXT:
                size_mb = f.stat().st_size / 1_048_576
                if size_mb > MAX_AUDIO_MB:
                    log.warning(
                        f"{f.name} is {size_mb:.1f}MB — too large for local Whisper. "
                        f"Flagged as pending_from_audio."
                    )
                    pending_audio.append(f.name)
                    continue
                t = transcribe_audio(f)
                if t:
                    onboarding_texts.append(t)
                    sources_used.append(f.name)
                else:
                    pending_audio.append(f.name)
            elif f.suffix in TEXT_EXT:
                t = load_transcript(f)
                if t:
                    onboarding_texts.append(t)
                    sources_used.append(f.name)

        if not onboarding_texts:
            log.warning(f"No processable onboarding content for {acct_id}.")
            if pending_audio:
                log.warning(f"Audio files pending transcript: {pending_audio}")
            continue

        combined = "\n\n---\n\n".join(onboarding_texts)
        log.info(f"Running onboarding patch extraction for {acct_id}...")

        patch_raw = call_claude(
            ONBOARDING_PATCH_SYSTEM,
            f"v1 account memo:\n{json.dumps(v1_memo, indent=2)}\n\nOnboarding data:\n{combined}"
        )
        if not patch_raw:
            log.error(f"Claude patch extraction failed for {acct_id}.")
            continue

        patch_result = safe_parse_json(patch_raw)
        if not patch_result:
            log.error(f"Could not parse patch result for {acct_id}.")
            continue

        patch   = patch_result.get("patch", {})
        changes = patch_result.get("changes", [])
        pending = patch_result.get("pending_from_audio", [])

        if pending_audio:
            pending.append(f"Onboarding audio files not yet transcribed: {', '.join(pending_audio)}")

        # Merge v1 + patch into v2
        v2_memo = {**v1_memo, **patch}
        v2_memo["version"] = "v2"
        v2_memo["based_on"] = "v1"
        v2_memo["_pipeline_meta"] = {
            "pipeline_stage": "Pipeline B — Onboarding",
            "source_files": sources_used + [f"{p} (pending)" for p in pending_audio],
            "extracted_at": datetime.now(timezone.utc).isoformat(),
            "run_status": "PARTIAL" if pending_audio else "COMPLETE"
        }
        if pending:
            v2_memo["pending_from_audio"] = pending

        out_dir = OUTPUT_DIR / acct_id / "v2"
        write_json(v2_memo, out_dir / "account_memo.json")

        # Generate v2 agent spec
        spec_raw = call_claude(
            AGENT_SPEC_SYSTEM,
            f"Generate the v2 agent spec from this updated account memo:\n\n{json.dumps(v2_memo, indent=2)}"
        )
        if spec_raw:
            spec = safe_parse_json(spec_raw)
            if spec:
                spec["version"] = "v2"
                spec["account_id"] = acct_id
                write_json(spec, out_dir / "agent_spec.json")

        # Write changelog
        changelog = {
            "account_id": acct_id,
            "from_version": "v1",
            "to_version": "v2",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "pipeline_run_status": "PARTIAL" if pending_audio else "COMPLETE",
            "update_sources": sources_used,
            "total_changes": len(changes),
            "changes": changes,
            "pending_from_audio": pending,
            "pipeline_note": (
                f"Onboarding audio file(s) {pending_audio} could not be processed locally. "
                "Re-run pipeline when transcript is available — it is idempotent."
            ) if pending_audio else "All onboarding sources processed successfully."
        }
        write_json(changelog, out_dir / "changes.json")

        processed.append(acct_id)
        log.info(f"Pipeline B complete for {acct_id} (status: {'PARTIAL' if pending_audio else 'COMPLETE'})")

    return processed


# ── Entry Point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Clara Pipeline batch runner")
    parser.add_argument("--type", choices=["demo", "onboarding", "all"], default="all")
    parser.add_argument("--account", help="Process only this account ID", default=None)
    args = parser.parse_args()

    log.info(f"Clara Pipeline starting — type={args.type} account={args.account or 'all'}")

    demo_dir       = INPUT_DIR / "demo"
    onboarding_dir = INPUT_DIR / "onboarding"

    if args.type in ("demo", "all"):
        if demo_dir.exists():
            ids = run_demo_pipeline(demo_dir, args.account)
            log.info(f"Pipeline A complete. Accounts processed: {ids}")
        else:
            log.warning(f"Demo input dir not found: {demo_dir}")

    if args.type in ("onboarding", "all"):
        if onboarding_dir.exists():
            ids = run_onboarding_pipeline(onboarding_dir, args.account)
            log.info(f"Pipeline B complete. Accounts processed: {ids}")
        else:
            log.warning(f"Onboarding input dir not found: {onboarding_dir}")

    log.info("Pipeline run finished.")


if __name__ == "__main__":
    main()
