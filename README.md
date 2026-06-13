# Meeting Transcript → Jira Tickets + Slack Summary

A single-script agentic pipeline that processes raw meeting transcripts into structured Jira tickets and a Slack summary, designed for reliability with small local models (qwen2.5:3b) and performant with large API models (GPT-4/Claude).

## Architecture (5-Phase Pipeline)

```
transcript.txt
     │
     ▼
┌─────────────────────────────────────────────────────┐
│ Phase 1: LLM Extraction                             │
│ Single call → JSON (title, attendees, action_items,  │
│ decisions, questions). 3 retries.                    │
├─────────────────────────────────────────────────────┤
│ Phase 2: Jira User Resolution                       │
│ Search Jira for all attendees + item persons.        │
│ Filter by accountType="atlassian" (excludes bots).   │
├─────────────────────────────────────────────────────┤
│ Phase 3: Deterministic Classification               │
│ No LLM. Person proximity fallback, compound person   │
│ detection, deadline regex, confidence rules + boost. │
├─────────────────────────────────────────────────────┤
│ Phase 4: Per-Item Stateless LLM Calls               │
│ Each item gets a fresh prompt (~200 tokens).         │
│ Compound persons split into separate tickets.        │
│ Deterministic fallback on failure.                   │
├─────────────────────────────────────────────────────┤
│ Phase 5: Slack Summary + Self-Critique              │
│ Template-built blocks from memory. Validate all      │
│ items have tickets. Idempotent state saved.          │
└─────────────────────────────────────────────────────┘
     │
     ▼
Jira tickets (SCRUM-N) + Slack webhook
```

## Key Design Decisions

### Deterministic Fallbacks at Every Stage
The pipeline is built so that every phase has a non-LLM fallback:
- **Phase 1 fails** → hard exit (no transcript, no tickets)
- **Phase 2 fails** → continue without user resolution (tickets created unassigned)
- **Phase 3** → entirely deterministic (no LLM at all)
- **Phase 4 LLM fails** → `_create_ticket_direct()` creates the ticket with memory data
- **Phase 4 Slack/finish fails** → built deterministically from memory

### Stateless Per-Item Calls (Phase 4)
Originally implemented as a single agent loop session. The 3B model stalled after ~6 items due to growing context. Switched to N+1 stateless calls — each item gets one fresh system+user prompt (~200 tokens). The model never gets overwhelmed because it only sees one tiny task at a time.

### Semantic Dedup
Before creating a ticket, `_find_matching_item_id()` normalizes the summary (strips parenthetical notes, collapses whitespace) and compares against all stored items. If the same item+assignee already has a ticket, creation is skipped. This prevents duplicates when the LLM extracts similar items.

### Content-Hash Idempotency
Uses MD5 content hash of the transcript text (not file path) for idempotency. Old file-path SHA256 hashes are checked as backward-compatible fallback. The same transcript content is never reprocessed, even if the file is renamed.

### ADF Rich Descriptions
Jira tickets include Atlassian Document Format descriptions with meeting title, attendee list, and source item number. Wrapped in try/except — falls back to plain text if ADF construction fails.

## Prerequisites

- Python 3.10+
- A Jira Cloud account + API token
- A Slack workspace with Incoming Webhook
- An LLM provider (Ollama with qwen2.5:3b, or any LiteLLM-supported API)

## Setup

```bash
# 1. Create virtual environment
python -m venv venv

# 2. Activate it
# Windows:
venv\Scripts\activate
# Linux/Mac:
source venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Edit .env with your actual credentials
```

### Environment Variables

| Variable | Description |
|---|---|
| `LITELLM_MODEL` | Model identifier (e.g. `openai/qwen2.5:3b`) |
| `API_KEY` | API key (or `ollama` for local) |
| `API_BASE` | Base URL (e.g. `http://localhost:11434/v1`) |
| `JIRA_EMAIL` | Jira login email |
| `JIRA_API_TOKEN` | Jira API token |
| `JIRA_BASE_URL` | Jira instance URL |
| `JIRA_PROJECT_KEY` | Project key (e.g. `SCRUM`) |
| `SLACK_WEBHOOK_URL` | Slack incoming webhook URL |

## Usage

```bash
python main.py transcript.txt
```

Optional flags:
```bash
# Skip self-critique validation pass
python main.py transcript.txt --no-critique
```

## Transcript Format

Any raw meeting transcript works. The pipeline expects natural conversation with attendee names mentioned. Best results when:
- Speakers are identified (e.g. `Dev: text`)
- Action items include owner names
- Deadlines use natural language ("by Friday", "end of sprint")
- Decisions and questions are clearly stated

See `transcript.txt`, `new_transcript.txt`, `transcript_edge_cases.txt` for examples.

## Files

| File | Purpose |
|---|---|
| `main.py` | Full pipeline — all 5 phases, memory, tools, Slack builder |
| `requirements.txt` | Python dependencies |
| `.env.example` | Template for environment variables |
| `state.json` | Created at runtime for idempotency tracking |
| `transcript.txt` | Example meeting transcript |

## Error Handling

- **LLM calls** (Phase 1, 4): 3 retries, 120s timeout, fallback to deterministic creation
- **Jira API calls**: 2 retries with exponential backoff
- **Slack posting**: 3 retries; if all fail, summary printed to console
- **ADF construction**: try/except — falls back to plain text description
- **State file corruption**: treated as empty state (re-processes transcript)

## Known Limitations

- **Phase 1 extraction quality** depends heavily on the model. qwen2.5:3b may hallucinate items or miss owners. A GPT-4/Claude backend resolves most extraction issues without code changes.
- **Person proximity fallback** assumes names in the transcript match Jira display names. Nicknames or partial names may not resolve.
- **Deadline parsing** covers common patterns but not all date formats.
- **Cross-session dedup** is limited to exact content hash; edited transcripts are re-processed fully.
