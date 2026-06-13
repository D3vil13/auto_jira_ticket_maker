#!/usr/bin/env python3
import os, sys, json, hashlib, time, argparse, re
from pathlib import Path
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import requests
from dotenv import load_dotenv





STATE_FILE = Path("state.json")
_slack_blocks = None
_finished = False
_created_tickets = []
_failed_tickets = []
_known_users = {}


# ============================================================
# MEMORY LAYER (Layer 1)
# ============================================================
class AgentMemory:
    def __init__(self):
        self._store = {}

    def set(self, key, value):
        self._store[key] = value

    def get(self, key, default=None):
        return self._store.get(key, default)

    def keys(self, prefix=""):
        return sorted([k for k in self._store if k.startswith(prefix)])

    def delete(self, key):
        self._store.pop(key, None)

    def exists(self, key):
        return key in self._store

    def clear(self):
        self._store.clear()


memory = AgentMemory()


# ============================================================
# CONFIG
# ============================================================
def load_config():
    load_dotenv()
    required = [
        "LITELLM_MODEL", "API_KEY", "JIRA_BASE_URL", "JIRA_EMAIL",
        "JIRA_API_TOKEN", "JIRA_PROJECT_KEY", "SLACK_WEBHOOK_URL",
    ]
    missing = [v for v in required if not os.getenv(v)]
    if missing:
        print(f"[ERROR] Missing required env vars: {', '.join(missing)}")
        print("Copy .env.example to .env and fill in the values.")
        sys.exit(1)
    return {
        "model": os.getenv("LITELLM_MODEL"),
        "api_key": os.getenv("API_KEY"),
        "api_base": os.getenv("API_BASE"),
        "jira_base": urlparse(os.getenv("JIRA_BASE_URL"))._replace(path="", params="", query="", fragment="").geturl().rstrip("/"),
        "jira_email": os.getenv("JIRA_EMAIL"),
        "jira_token": os.getenv("JIRA_API_TOKEN"),
        "jira_project": os.getenv("JIRA_PROJECT_KEY"),
        "slack_webhook": os.getenv("SLACK_WEBHOOK_URL"),
        "self_critique": os.getenv("SELF_CRITIQUE", "true").lower() == "true",
    }


# ============================================================
# IDEMPOTENCY
# ============================================================
def _file_path_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _content_md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def check_idempotency(content_hash, file_path_hash=None):
    if not STATE_FILE.exists():
        return False
    state = json.loads(STATE_FILE.read_text())
    if content_hash in state:
        tickets = state[content_hash]
        print(f"Already processed - tickets: {tickets}")
        return True
    if file_path_hash and file_path_hash in state:
        tickets = state[file_path_hash]
        print(f"Already processed (old format) - tickets: {tickets}")
        return True
    return False


def save_state(h, tickets):
    state = {}
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
    state[h] = tickets
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ============================================================
# JIRA API HELPERS
# ============================================================
def _jira_auth(cfg):
    return (cfg["jira_email"], cfg["jira_token"])


def _jira_call(method, cfg, path, **kwargs):
    url = f"{cfg['jira_base']}{path}"
    print(f"  [JIRA] {method.__name__.upper()} {url}")
    for attempt in range(2):
        resp = None
        try:
            resp = method(url, auth=_jira_auth(cfg), timeout=(5, 10), **kwargs)
            if resp.status_code >= 400:
                print(f"  [JIRA] HTTP {resp.status_code}: {resp.text[:300]}")
                raise Exception(f"Jira returned HTTP {resp.status_code}")
            return resp.json()
        except requests.exceptions.Timeout:
            if attempt == 1:
                raise Exception("Jira timed out")
            print(f"  [RETRY] Jira timeout...")
            time.sleep(2)
        except requests.exceptions.ConnectionError as e:
            if attempt == 1:
                raise Exception(f"Jira connection failed: {e}")
            print(f"  [RETRY] Jira connection error...")
            time.sleep(2)
        except Exception as e:
            is_client_error = resp is not None and 400 <= resp.status_code < 500
            if attempt == 1 or is_client_error:
                raise
            print(f"  [RETRY] Jira failed: {e}")
            time.sleep(2)


def _jira_get(cfg, path, params=None):
    return _jira_call(requests.get, cfg, path, params=params)


def _jira_post(cfg, path, body):
    return _jira_call(requests.post, cfg, path, json=body)


# ============================================================
# USER RESOLUTION
# ============================================================
def search_jira_users(query):
    try:
        data = _jira_get(CFG, "/rest/api/3/user/search", {"query": query})
        for u in data:
            acct_type = u.get("accountType", "")
            if acct_type in ("app", "customer"):
                continue
            name = u["displayName"].strip().lower()
            _known_users[name] = u["accountId"]
            memory.set(f"user:{name}:account_id", u["accountId"])
            memory.set(f"user:{name}:display_name", u["displayName"])
        return json.dumps([{"accountId": u["accountId"], "displayName": u["displayName"]}
                           for u in data if u.get("accountType", "") not in ("app", "customer")])
    except Exception as e:
        print(f"  [JIRA] User search failed: {e}")
        return json.dumps([])


def _resolve_assignee(text):
    text_lower = text.lower()
    text_clean = re.sub(r'[^a-z0-9\s]', '', text_lower)
    for name, aid in sorted(_known_users.items(), key=lambda x: -len(x[0])):
        if name in text_clean:
            return aid
    return ""


# ============================================================
# DETERMINISTIC DATE RESOLVER (Layer 2)
# ============================================================
def _next_weekday(today, target_weekday):
    days_ahead = target_weekday - today.weekday()
    if days_ahead <= 0:
        days_ahead += 7
    return today + timedelta(days=days_ahead)


DEADLINE_PATTERNS = [
    (re.compile(r"end of (this )?week", re.I), lambda m, today: _next_weekday(today, 4)),
    (re.compile(r"(next|this) sprint", re.I), lambda m, today: today + timedelta(days=14)),
    (re.compile(r"due (on |by )?(\d{4}-\d{2}-\d{2})", re.I), lambda m, today: datetime.strptime(m.group(2), "%Y-%m-%d").date() if len(m.groups()) >= 2 and m.group(2) else today + timedelta(days=1)),
    (re.compile(r"(\d+) days?", re.I), lambda m, today: today + timedelta(days=int(m.group(1)))),
    (re.compile(r"yesterday", re.I), lambda m, today: today - timedelta(days=1)),
    (re.compile(r"(by |before )?(this |next )?friday", re.I), lambda m, today: _next_weekday(today, 4)),
    (re.compile(r"(by |before )?(this |next )?wednesday", re.I), lambda m, today: _next_weekday(today, 2)),
    (re.compile(r"by end of (this )?week", re.I), lambda m, today: _next_weekday(today, 4)),
    (re.compile(r"asap", re.I), lambda m, today: today + timedelta(days=1)),
    (re.compile(r"before next sprint", re.I), lambda m, today: today + timedelta(days=14)),
    (re.compile(r"(by |before |end of )?(this |next )?sprint", re.I), lambda m, today: today + timedelta(days=14)),
    (re.compile(r"by (this |next |end of )?week", re.I), lambda m, today: _next_weekday(today, 4)),
    (re.compile(r"by tomorrow", re.I), lambda m, today: today + timedelta(days=1)),
]


def resolve_deadline(text, today=None):
    if not text or not text.strip():
        return ""
    text = text.strip()
    if today is None:
        today = datetime.now().date()
    for pattern, resolver in DEADLINE_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                result = resolver(match, today)
                return result.isoformat()
            except Exception:
                continue
    return ""


# ============================================================
# PARSE ACTION ITEM — regex fallback for owner + due date
# ============================================================
def _parse_action_item(text):
    """Extract owner and due date from item text. Returns (cleaned_text, owner, due_text)."""
    if not text or not text.strip():
        return text, "", ""
    clean = text.strip()
    owner = ""
    due_text = ""

    owner_patterns = [
        re.compile(r'(?:owner|assigned to|assignee|responsible)\s*:\s*([^\n,;]+)', re.I),
        re.compile(r'\b(?:by|from)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b'),
    ]
    for pat in owner_patterns:
        m = pat.search(clean)
        if m:
            owner = m.group(1).strip()
            clean = pat.sub('', clean).strip()
            break

    due_patterns = [
        re.compile(r'(?:due|deadline|by|target)\s*(?:date)?\s*:\s*(\d{4}-\d{2}-\d{2})', re.I),
        re.compile(r'(?:due|deadline|by|target)\s*(?:date)?\s*:\s*(\d{1,2}[\/\-]\d{1,2}(?:[\/\-]\d{2,4})?)', re.I),
    ]
    for pat in due_patterns:
        m = pat.search(clean)
        if m:
            due_text = m.group(1).strip()
            clean = pat.sub('', clean).strip()
            break

    clean = re.sub(r'\s+', ' ', clean).strip()
    return clean, owner.lower() if owner else "", due_text


# ============================================================
# ADF DESCRIPTION BUILDER — rich Jira ticket descriptions
# ============================================================
def _build_adf_description(description, summary, item_id=None):
    """Build an ADF description with meeting context and source links."""
    title = memory.get("extraction:title", "Meeting")
    attendees_raw = memory.get("extraction:attendees", "[]")
    try:
        attendees = json.loads(attendees_raw)
    except (json.JSONDecodeError, TypeError):
        attendees = []

    attendee_line = ""
    if attendees:
        names = []
        for a in attendees:
            if isinstance(a, dict):
                names.append(a.get("name", str(a)))
            else:
                names.append(str(a))
        attendee_line = "Attendees: " + ", ".join(names)

    content = [
        {"type": "paragraph", "content": [{"type": "text", "text": description}]},
        {"type": "rule"},
        {"type": "paragraph", "content": [{"type": "text", "text": f"Meeting: {title}", "marks": [{"type": "strong"}]}]},
    ]
    if attendee_line:
        content.append({"type": "paragraph", "content": [{"type": "text", "text": attendee_line}]})
    if item_id:
        content.append({"type": "paragraph", "content": [{"type": "text", "text": f"Source item #{item_id}"}]})

    return {"type": "doc", "version": 1, "content": content}


# ============================================================
# DETERMINISTIC CONFIDENCE CLASSIFIER (Layer 2)
# ============================================================
LOW_KEYWORDS = [
    "maybe", "look into", "consider", "might", "could", "think about",
    "explore", "potentially", "just a thought", "option", "perhaps",
    "we should look", "we could", "one idea", "something to think about",
    "not sure", "we can think", "maybe we",
]


def classify_confidence(keywords, person_name):
    has_low = any(any(lk in kw.lower() for lk in LOW_KEYWORDS) for kw in keywords if kw)
    has_person = bool(person_name and person_name.strip())
    if has_low:
        return "low", ["needs-review"]
    elif not has_person:
        return "medium", ["needs-assignment"]
    else:
        return "high", []


# ============================================================
# TICKET CREATION (Layer 3: dedup + memory overrides)
# ============================================================
def _normalize_summary(s):
    s = re.sub(r'\(.*?\)', '', s)
    s = re.sub(r'\s+', ' ', s)
    return s.lower().strip()

def _find_matching_item_id(summary):
    norm = _normalize_summary(summary)
    for key in memory.keys("item:"):
        if not key.endswith(":summary"):
            continue
        parts = key.split(":")
        if len(parts) >= 2:
            item_id = parts[1]
        else:
            continue
        stored = _normalize_summary(memory.get(key, ""))
        if stored == norm or (len(norm) >= 8 and len(stored) >= 8 and (norm in stored or stored in norm)):
            return item_id
    return None


def _get_ticket_entries(item_id):
    raw = memory.get(f"ticket:{item_id}:entries", "[]")
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []

def _add_ticket_entry(item_id, key, url, assignee_id, assignee_name=""):
    entries = _get_ticket_entries(item_id)
    entries.append({"key": key, "url": url, "assignee": assignee_id, "assignee_name": assignee_name})
    memory.set(f"ticket:{item_id}:entries", json.dumps(entries))

def create_jira_ticket(summary, description, assignee_account_id="", labels=None, assignee="", duedate=""):
    item_id = _find_matching_item_id(summary)

    # DEDUP CHECK — skip if same item + same assignee already exists
    if item_id:
        for entry in _get_ticket_entries(item_id):
            if entry.get("assignee") == assignee_account_id:
                memory.set(f"item:{item_id}:status", "created")
                return json.dumps({"key": entry["key"], "url": entry["url"], "note": "already created for this assignee"})

    # OVERRIDE assignee from memory (prevents hallucinated IDs)
    if item_id:
        person = memory.get(f"item:{item_id}:person", "").strip().lower()
        if person and person in _known_users:
            assignee_account_id = _known_users[person]

    # OVERRIDE labels from memory
    if item_id:
        stored_labels = json.loads(memory.get(f"item:{item_id}:labels", "[]"))
        labels = stored_labels

    # OVERRIDE duedate from memory
    if item_id:
        stored_date = memory.get(f"item:{item_id}:duedate", "")
        if stored_date:
            duedate = stored_date

    aid = assignee_account_id or assignee or _resolve_assignee(summary + " " + description)
    try:
        adf_desc = _build_adf_description(description, summary, item_id)
    except Exception:
        adf_desc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": description}]}]}
    body = {
        "fields": {
            "project": {"key": CFG["jira_project"]},
            "issuetype": {"name": "Task"},
            "summary": summary,
            "description": adf_desc,
            "labels": labels or [],
        }
    }
    if aid:
        body["fields"]["assignee"] = {"accountId": aid}
    if duedate:
        body["fields"]["duedate"] = duedate

    try:
        data = _jira_post(CFG, "/rest/api/3/issue", body)
        key = data["key"]
        url = f"{CFG['jira_base']}/browse/{key}"
        _created_tickets.append(key)

        if item_id:
            person_name = memory.get(f"item:{item_id}:person", "").strip().lower() if item_id else ""
            _add_ticket_entry(item_id, key, url, aid, person_name)
            memory.set(f"item:{item_id}:status", "created")
        else:
            idx = len(memory.keys("item:"))
            memory.set(f"item:{idx}:summary", summary)
            memory.set(f"item:{idx}:status", "created")
            _add_ticket_entry(str(idx), key, url, aid, "")

        return json.dumps({"key": key, "url": url})
    except Exception as e:
        err = f"Failed to create ticket for '{summary}': {e}"
        _failed_tickets.append(summary)
        return json.dumps({"error": err})


# ============================================================
# SLACK SUMMARY BUILDER (Layer 4: deterministic template)
# ============================================================
def _build_deterministic_summary():
    """Build a plain-text meeting summary from memory (no LLM)."""
    title = memory.get("extraction:title", "Meeting Summary")
    lines = [f"# {title}", ""]

    decisions_raw = memory.get("extraction:decisions", "[]")
    try:
        decisions = json.loads(decisions_raw)
    except (json.JSONDecodeError, TypeError):
        decisions = []
    if decisions:
        lines.append("## Decisions")
        for d in decisions:
            lines.append(f"- {d}")
        lines.append("")

    ticket_lines = []
    for key in memory.keys("ticket:"):
        if not key.endswith(":entries"):
            continue
        parts = key.split(":")
        if len(parts) >= 2:
            item_id = parts[1]
        else:
            continue
        entries = _get_ticket_entries(item_id)
        item_summary = memory.get(f"item:{item_id}:summary", "")[:60]
        for entry in entries:
            ticket_lines.append(f"- {entry['key']}: {item_summary}")

    if ticket_lines:
        lines.append("## Tickets Created")
        lines.extend(ticket_lines)
        lines.append("")

    if _failed_tickets:
        lines.append("## Failed to Create")
        for f in _failed_tickets:
            lines.append(f"- {f}")
        lines.append("")

    summary_text = "\n".join(lines)
    memory.set("extraction:summary_text", summary_text)
    return summary_text


def build_slack_blocks_from_memory():
    title = memory.get("extraction:title", "Meeting Summary")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title}}
    ]

    summary_text = memory.get("extraction:summary_text", "")
    if summary_text:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"```{summary_text[:1000]}```"}})

    decisions_raw = memory.get("extraction:decisions", "[]")
    try:
        decisions = json.loads(decisions_raw)
    except (json.JSONDecodeError, TypeError):
        decisions = []
    if decisions:
        text = "*Decisions Made:*\n" + "\n".join(f"• {d}" for d in decisions)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    questions_raw = memory.get("extraction:questions", "[]")
    try:
        questions = json.loads(questions_raw)
    except (json.JSONDecodeError, TypeError):
        questions = []
    if questions:
        text = "*Open Questions:*\n" + "\n".join(f"• {q}" for q in questions)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    ticket_lines = []
    for key in memory.keys("ticket:"):
        if not key.endswith(":entries"):
            continue
        parts = key.split(":")
        if len(parts) >= 2:
            item_id = parts[1]
        else:
            continue
        entries = _get_ticket_entries(item_id)
        item_summary = memory.get(f"item:{item_id}:summary", "")
        confidence = memory.get(f"item:{item_id}:confidence", "high")
        duedate = memory.get(f"item:{item_id}:duedate", "")

        for entry in entries:
            tkey = entry["key"]
            url = entry["url"]
            assignee_name = entry.get("assignee_name", "").title() or "Unassigned"
            parts_list = [f"• <{url}|{tkey}> — {item_summary} — *{assignee_name}*"]
            if confidence in ("medium", "low"):
                parts_list.append(f"[{confidence}]")
            if duedate:
                parts_list.append(f"(due: {duedate})")
            ticket_lines.append(" ".join(parts_list))

    if ticket_lines:
        text = "*Tickets Created:*\n" + "\n".join(ticket_lines)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    if _failed_tickets:
        text = "*Failed to Create:*\n" + "\n".join(f"• {f}" for f in _failed_tickets)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    return {"blocks": blocks}


def post_slack_summary():
    global _slack_blocks
    _slack_blocks = build_slack_blocks_from_memory()
    count = len(_slack_blocks["blocks"])
    return json.dumps({"status": "blocks_saved", "block_count": count})


def actually_post_slack(cfg):
    global _slack_blocks
    if not _slack_blocks:
        print("[SLACK] No summary to post")
        return
    try:
        for attempt in range(3):
            try:
                resp = requests.post(cfg["slack_webhook"], json=_slack_blocks, timeout=15)
                resp.raise_for_status()
                print("[SLACK] Summary posted successfully")
                return
            except Exception as e:
                if attempt == 2:
                    raise
                print(f"  [RETRY] Slack POST failed: {e}")
                time.sleep(2 ** attempt)
    except Exception as e:
        print(f"[SLACK] Failed to post: {e}")
        print("[FALLBACK] Summary printed below:")
        print(json.dumps(_slack_blocks, indent=2))


# ============================================================
# TOOLS
# ============================================================
def finish(message):
    global _finished
    _finished = True
    return json.dumps({"status": "done", "message": message})


def memory_get(key):
    return json.dumps({"key": key, "value": memory.get(key)})


def memory_keys(prefix):
    keys = memory.keys(prefix)
    return json.dumps({"prefix": prefix, "keys": keys})


# ============================================================
# SYSTEM PROMPTS
# ============================================================
EXTRACTION_PROMPT = """Extract structured data from this meeting transcript.
Return ONLY valid JSON with this exact structure (no markdown, no code fences, no extra text):

{
  "title": "meeting title or null",
  "date": "meeting date or null",
  "attendees": ["name1", "name2"],
  "action_items": [
    {
      "summary": "short task description (do NOT include assignee name here)",
      "person": "assignee first name ONLY (e.g. 'vinay', 'purv', 'kanishk', 'dev') or null if no clear owner",
      "deadline_text": "raw deadline phrase or null if none",
      "description": "full context from transcript",
      "keywords": ["exact phrases from transcript showing commitment"]
    }
  ],
  "decisions": ["decision 1"],
  "open_questions": ["question 1"]
}

CRITICAL RULES:
- The "person" field MUST contain ONLY the assignee's first name (just the name, no titles or extra text).
- If someone is assigned a task, their name goes in "person". Do NOT put it in "summary".
- The "summary" field is the task description ONLY, no names.
- For keywords, include exact phrases from the transcript.
  High-commitment: "I need you to", "you will", "must", "non-negotiable", "due by", "high priority", "handle it", "push a fix"
  Low-commitment: "maybe", "we should look into", "consider", "might", "could", "just a thought", "option"
- If no clear owner, set "person" to null.
- DO NOT include items from a bullet list summary section at the bottom — only extract from the conversation dialogue above.
- DO NOT put open questions in action_items. Only task assignments with clear ownership go in action_items.
- AVOID duplicates: if the same task is mentioned twice (once in conversation and once in a summary list), include it only once."""

SYSTEM_PROMPT = """You are an automated meeting assistant. Pending action items are listed below with full details including assignee account IDs.

For EACH item in the list (one at a time, in order):
1. Call `create_jira_ticket()` with the item's summary, description, and assignee_account_id.
   Do NOT include labels, duedate, or assignee params.
2. Repeat until all items have tickets.

When ALL items have tickets, call `post_slack_summary()` (no arguments).
Then call `finish()` with a brief message."""


# ============================================================
# LLM CALL
# ============================================================
def _llm_call(cfg, messages, tools=None):
    url = f"{cfg['api_base'].rstrip('/')}/chat/completions"
    body = {
        "model": cfg["model"].split("/", 1)[-1],
        "messages": messages,
        "stream": False,
    }
    if tools:
        body["tools"] = tools
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    resp = requests.post(url, headers=headers, json=body, timeout=120)
    resp.raise_for_status()
    return resp.json()


def _extract_json_from_text(text):
    if not text:
        return None
    match = re.search(r'```(?:json)?\s*\n?(\{.*?\})\n?\s*```', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = text[start:end+1]
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
    return None


def _parse_text_tool_call(content):
    if not content:
        return None
    candidates = []
    match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content, re.DOTALL)
    if match:
        candidates.append(match.group(1))
    start = content.find("{")
    end = content.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidates.append(content[start:end+1])
    if content.strip().startswith("{"):
        candidates.append(content.strip())
    for raw in candidates:
        raw = raw.strip()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "name" in parsed:
            args = parsed.get("arguments", {})
            return {
                "id": "call_text_1",
                "type": "function",
                "function": {
                    "name": parsed["name"],
                    "arguments": json.dumps(args) if isinstance(args, dict) else str(args),
                },
            }
    return None


# ============================================================
# PHASE 1: STRUCTURED EXTRACTION
# ============================================================
def extract_structured_data(cfg, transcript_text):
    print(f"\n{'='*60}")
    print("[PHASE 1] Extracting structured data from transcript...")

    today_str = datetime.now().strftime("%A, %Y-%m-%d")
    messages = [
        {"role": "system", "content": EXTRACTION_PROMPT},
        {"role": "user", "content": f"Today is {today_str}.\n\nHere is the meeting transcript:\n\n{transcript_text}"},
    ]

    for attempt in range(3):
        try:
            data = _llm_call(cfg, messages)
            content = data["choices"][0]["message"]["content"] or ""
            parsed = _extract_json_from_text(content)
            if parsed and "action_items" in parsed:
                title = parsed.get("title") or "Meeting Summary"
                memory.set("extraction:title", title)
                memory.set("extraction:attendees", json.dumps(parsed.get("attendees", [])))
                memory.set("extraction:decisions", json.dumps(parsed.get("decisions", [])))
                memory.set("extraction:questions", json.dumps(parsed.get("open_questions", [])))

                items = parsed.get("action_items", [])
                for idx, item in enumerate(items, start=1):
                    memory.set(f"item:{idx}:summary", item.get("summary", ""))
                    person_val = item.get("person") or ""
                    if isinstance(person_val, list):
                        person_val = " & ".join(str(p) for p in person_val)
                    if person_val and person_val.strip().lower() in ("null", "none"):
                        person_val = ""
                    memory.set(f"item:{idx}:person", person_val)
                    memory.set(f"item:{idx}:deadline_text", item.get("deadline_text") or "")
                    memory.set(f"item:{idx}:description", item.get("description") or "")
                    memory.set(f"item:{idx}:keywords", json.dumps(item.get("keywords", [])))
                    memory.set(f"item:{idx}:status", "pending")

                print(f"  [EXTRACT] Title: {memory.get('extraction:title')}")
                print(f"  [EXTRACT] Attendees: {parsed.get('attendees', [])}")
                print(f"  [EXTRACT] Action items: {len(items)}")
                print(f"  [EXTRACT] Decisions: {len(parsed.get('decisions', []))}")
                print(f"  [EXTRACT] Questions: {len(parsed.get('open_questions', []))}")
                return True
            else:
                print(f"  [EXTRACT] Attempt {attempt+1}: Invalid format, retrying...")
                print(f"  Raw response: {content[:300]}")
        except Exception as e:
            print(f"  [EXTRACT] Attempt {attempt+1} failed: {e}")
            time.sleep(2)

    print("[ERROR] Failed to extract structured data after 3 attempts")
    return False


# ============================================================
# PHASE 2: RESOLVE USERS
# ============================================================
def resolve_users(cfg):
    print(f"\n{'='*60}")
    print("[PHASE 2] Resolving Jira users...")

    attendees_raw = memory.get("extraction:attendees", "[]")
    try:
        attendees = json.loads(attendees_raw)
    except (json.JSONDecodeError, TypeError):
        attendees = []

    names_to_search = set()
    for name in attendees:
        if name and name.strip():
            names_to_search.add(name.strip().lower())

    for key in memory.keys("item:"):
        if not key.endswith(":person"):
            continue
        person_raw = memory.get(key, "")
        if isinstance(person_raw, list):
            person_raw = " & ".join(str(p) for p in person_raw)
        person = str(person_raw).strip().lower()
        if person:
            names_to_search.add(person)

    for name in sorted(names_to_search):
        search_jira_users(name)

    found = list(_known_users.keys())
    print(f"  [USERS] Found: {found}")


# ============================================================
# PHASE 3: CLASSIFY + DATE CALC
# ============================================================
def classify_items_deterministically(today=None):
    print(f"\n{'='*60}")
    print("[PHASE 3] Classifying confidence and resolving deadlines...")

    if today is None:
        today = datetime.now().date()

    item_count = 0
    seen_ids = set()
    for key in memory.keys("item:"):
        if not key.endswith(":summary"):
            continue
        parts = key.split(":")
        if len(parts) < 2:
            continue
        item_id = parts[1]
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        person = memory.get(f"item:{item_id}:person", "")
        summary = memory.get(f"item:{item_id}:summary", "?")

        # Fallback: if person is empty, search description for assignment patterns
        if not person:
            description = memory.get(f"item:{item_id}:description", "")
            raw_text = (summary + " " + description).lower()
            clean_text = re.sub(r'[^a-z0-9\s]', '', raw_text)
            verbs = ["will","need","to handle","assigned","own","take","set",
                     "write","build","fix","review","handle","create","implement",
                     "develop","investigate","integrate","migrate","update"]
            real_names = {n for n in _known_users
                          if n.isalpha() and len(n) <= 15}

            # Pass 1: adjacency (name + verb adjacent)
            for name in sorted(real_names, key=lambda n: -len(n)):
                if any(f"{name} {v}" in clean_text for v in verbs):
                    person = name
                    memory.set(f"item:{item_id}:person", name)
                    break

            # Pass 2: proximity (name and verb both appear anywhere)
            if not person:
                for name in sorted(real_names, key=lambda n: -len(n)):
                    if name in clean_text and any(v in clean_text for v in verbs):
                        person = name
                        memory.set(f"item:{item_id}:person", name)
                        break

        # Pass 3: Compound person detection (X and Y, X and I)
        if person:
            desc = memory.get(f"item:{item_id}:description", "")
            raw_c = (summary + " " + desc).lower()
            clean_c = re.sub(r'[^a-z0-9\s]', '', raw_c)
            p_lower = person.lower()
            real_names = {n for n in _known_users if n.isalpha() and len(n) <= 15}
            for other in sorted(real_names, key=lambda n: -len(n)):
                if other == p_lower:
                    continue
                if f"{p_lower} and {other}" in clean_c or f"{other} and {p_lower}" in clean_c:
                    person = f"{p_lower} & {other}" if p_lower < other else f"{other} & {p_lower}"
                    memory.set(f"item:{item_id}:person", person)
                    break
            # "X and I" → map I to dev (primary speaker)
            if " & " not in person and " and i" in clean_c and "dev" in real_names and p_lower != "dev":
                if f"{p_lower} and i" in clean_c:
                    person = f"{p_lower} & dev" if p_lower < "dev" else f"dev & {p_lower}"
                    memory.set(f"item:{item_id}:person", person)

        # Deadline: use description as fallback if deadline_text is empty
        deadline_text = memory.get(f"item:{item_id}:deadline_text", "")
        if not deadline_text:
            fallback_desc = memory.get(f"item:{item_id}:description", "")
            if fallback_desc:
                deadline_text = fallback_desc

        # _parse_action_item fallback: extract owner + due from item text when missing
        comb_text = f"{summary} {memory.get(f'item:{item_id}:description', '')}"
        if not person:
            _, parsed_owner, _ = _parse_action_item(comb_text)
            if parsed_owner:
                person = parsed_owner
                memory.set(f"item:{item_id}:person", person)
        if not deadline_text or not resolve_deadline(deadline_text, today):
            _, _, parsed_due = _parse_action_item(comb_text)
            if parsed_due:
                memory.set(f"item:{item_id}:deadline_text", parsed_due)
                deadline_text = parsed_due

        keywords_raw = memory.get(f"item:{item_id}:keywords", "[]")
        try:
            keywords = json.loads(keywords_raw)
        except (json.JSONDecodeError, TypeError):
            keywords = []

        confidence, labels = classify_confidence(keywords, person)

        # Confidence refinement: boost on explicit Action:/Owner: patterns
        if confidence == "low":
            boost_patterns = [
                re.compile(r'\bAction\s*:', re.I),
                re.compile(r'\bOwner\s*:', re.I),
                re.compile(r'\bAssigned to\s*:', re.I),
            ]
            if any(p.search(comb_text) for p in boost_patterns):
                confidence = "medium"
                labels = [l for l in labels if l != "needs-review"]
                if "needs-assignment" not in labels:
                    labels.append("needs-assignment")
        elif confidence == "medium":
            boost_patterns = [
                re.compile(r'\bAction\s*:', re.I),
                re.compile(r'\bOwner\s*:', re.I),
                re.compile(r'\bAssigned to\s*:', re.I),
            ]
            if any(p.search(comb_text) for p in boost_patterns):
                confidence = "high"
                labels = [l for l in labels if l != "needs-assignment"]

        duedate = resolve_deadline(deadline_text, today)

        memory.set(f"item:{item_id}:confidence", confidence)
        memory.set(f"item:{item_id}:labels", json.dumps(labels))
        memory.set(f"item:{item_id}:duedate", duedate)

        print(f"  [CLASSIFY] #{item_id}: [{confidence}] {summary} (person={person}) -> labels={labels}, duedate={duedate}")
        item_count += 1

    print(f"  [CLASSIFY] {item_count} items classified")


# ============================================================
# PHASE 4: STATELESS PER-ITEM LLM CALLS
# ============================================================
def _llm_call_fresh(cfg, system_prompt, user_prompt, tools):
    """Stateless LLM call: system + user, no history."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return _llm_call(cfg, messages, tools)


ITEM_TOOL = [{
    "type": "function",
    "function": {
        "name": "create_jira_ticket",
        "description": "Create a Jira ticket. Use the exact summary and account_id provided.",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Ticket title"},
                "description": {"type": "string", "description": "Full description"},
                "assignee_account_id": {"type": "string", "description": "Jira accountId or empty string"},
            },
            "required": ["summary", "description"],
        },
    },
}]

POST_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "post_slack_summary",
            "description": "Post meeting summary to Slack. No arguments.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Signal all work is complete.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string", "description": "Summary of what was done"}},
                "required": ["message"],
            },
        },
    },
]


def _create_ticket_direct(item_id, summary, description, account_id, labels, duedate):
    """Deterministic ticket creation fallback."""
    result_str = create_jira_ticket(summary, description, account_id, labels, "", duedate)
    try:
        result = json.loads(result_str)
        if "key" in result:
            print(f"      -> Deterministic: {result['key']}")
            return result
    except json.JSONDecodeError:
        pass
    print(f"      -> Deterministic failed: {result_str[:200]}")
    return None


def process_items_stateless(cfg):
    """Phase 4: Create tickets with one stateless LLM call per item."""
    global _created_tickets, _slack_blocks, _finished

    print(f"\n{'='*60}")
    print("[PHASE 4] Creating tickets via per-item stateless calls...")

    item_ids = sorted([
        k.split(":")[1] for k in memory.keys("item:")
        if k.endswith(":status") and memory.get(k) == "pending"
    ], key=int)

    if not item_ids:
        print("[PHASE 4] No pending items.")
        _finished = True
        return True

    print(f"[PHASE 4] {len(item_ids)} items to process")
    created = 0

    for item_id in item_ids:
        summary = memory.get(f"item:{item_id}:summary", "")
        description = memory.get(f"item:{item_id}:description", "")
        person = memory.get(f"item:{item_id}:person", "")
        labels_raw = memory.get(f"item:{item_id}:labels", "[]")
        duedate = memory.get(f"item:{item_id}:duedate", "")

        try:
            labels = json.loads(labels_raw)
        except (json.JSONDecodeError, TypeError):
            labels = []

        account_id = _known_users.get(person.lower(), "") if person else ""

        # Second-chance compound detection from description (catches Phase 3 misses)
        if person and "&" not in person:
            desc = memory.get(f"item:{item_id}:description", "")
            raw_c = (summary + " " + desc).lower()
            clean_c = re.sub(r'[^a-z0-9\s]', '', raw_c)
            real_names = {n for n in _known_users if n.isalpha() and len(n) <= 15}
            p_lower = person.lower()
            for other in sorted(real_names, key=lambda n: -len(n)):
                if other == p_lower:
                    continue
                if f"{p_lower} and {other}" in clean_c or f"{other} and {p_lower}" in clean_c:
                    person = f"{p_lower} & {other}" if p_lower < other else f"{other} & {p_lower}"
                    memory.set(f"item:{item_id}:person", person)
                    break
            if " & " not in person and " and i" in clean_c and "dev" in real_names and p_lower != "dev":
                if f"{p_lower} and i" in clean_c:
                    person = f"{p_lower} & dev" if p_lower < "dev" else f"dev & {p_lower}"
                    memory.set(f"item:{item_id}:person", person)

        # Split compound persons: "dev & kanishk" → [dev, kanishk]
        sub_persons = [p.strip().lower() for p in re.split(r'\s*[&,]\s*|\s+and\s+', person) if p.strip()]
        is_compound = len(sub_persons) > 1

        if is_compound:
            print(f"\n  [ITEM #{item_id}] {summary} (compound: {', '.join(sub_persons)})")
            for sub in sub_persons:
                sub_aid = _known_users.get(sub, "")
                memory.set(f"item:{item_id}:person", sub)
                _create_ticket_direct(item_id, summary, description, sub_aid, labels, duedate)
                created += 1
            memory.set(f"item:{item_id}:person", sub_persons[0])
            continue

        if _get_ticket_entries(item_id):
            keys = ", ".join(e["key"] for e in _get_ticket_entries(item_id))
            print(f"  [SKIP #{item_id}] Already has {keys}")
            continue

        print(f"\n  [ITEM #{item_id}] {summary}")
        print(f"    assignee: {person or 'unassigned'} (id: {account_id or 'none'})")

        # Stateless LLM call for this item
        sys_prompt = "You create exactly one Jira ticket per call. Use the exact summary and account_id provided."
        usr_prompt = (
            f"Create this Jira ticket exactly as specified:\n"
            f"- summary: {summary}\n"
            f"- description: {description}\n"
            f"- assignee_account_id: {account_id}\n"
            f"\nCall create_jira_ticket() with these exact values. Do not modify them."
        )

        try:
            data = _llm_call_fresh(cfg, sys_prompt, usr_prompt, ITEM_TOOL)
            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls")

            if not tool_calls:
                maybe_tc = _parse_text_tool_call(msg.get("content") or "")
                if maybe_tc:
                    tool_calls = [maybe_tc]

            handled = False
            if tool_calls:
                for tc in tool_calls:
                    if tc["function"]["name"] != "create_jira_ticket":
                        continue
                    try:
                        fn_args = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError:
                        fn_args = {}
                    result_str = create_jira_ticket(
                        summary=summary,
                        description=description,
                        assignee_account_id=fn_args.get("assignee_account_id", account_id),
                    )
                    result = json.loads(result_str)
                    if "key" in result:
                        print(f"    -> LLM created: {result['key']}")
                        created += 1
                        handled = True
                    else:
                        print(f"    -> LLM error: {result.get('error', '?')}")

            if not handled:
                print(f"    -> LLM failed, falling back to deterministic...")
                _create_ticket_direct(item_id, summary, description, account_id, labels, duedate)
                created += 1

        except Exception as e:
            print(f"    -> LLM call error: {e}, falling back to deterministic...")
            _create_ticket_direct(item_id, summary, description, account_id, labels, duedate)
            created += 1

    print(f"\n[PHASE 4] {created} tickets created via LLM + deterministic fallback")

    # One stateless call for Slack posting + finish
    print(f"\n{'='*60}")
    print("[PHASE 4] Posting Slack summary and finishing...")

    try:
        data2 = _llm_call_fresh(
            cfg,
            "All tickets are created. Post the Slack summary, then signal done.",
            f"All {len(_created_tickets)} tickets have been created. Call post_slack_summary() then finish().",
            POST_TOOLS,
        )
        msg2 = data2["choices"][0]["message"]
        tool_calls2 = msg2.get("tool_calls")

        if tool_calls2:
            for tc in tool_calls2:
                fn_name = tc["function"]["name"]
                try:
                    fn_args = json.loads(tc["function"]["arguments"])
                except json.JSONDecodeError:
                    fn_args = {}
                if fn_name == "post_slack_summary":
                    post_slack_summary()
                    print(f"  [TOOL] post_slack_summary() called")
                elif fn_name == "finish":
                    finish(fn_args.get("message", ""))
                    print(f"  [TOOL] finish() called")
        else:
            # Fallback: do it directly
            post_slack_summary()
            finish("All tickets created and summary built.")
            print(f"  [FALLBACK] post_slack_summary() + finish() called directly")

    except Exception as e:
        print(f"  [PHASE 4] Slack/finish call failed: {e}")
        post_slack_summary()
        _finished = True

    return True


# ============================================================
# SELF-CRITIQUE / VALIDATION
# ============================================================
def self_critique(cfg=None):
    if not _slack_blocks:
        print("[SELF-CRITIQUE] No summary to review")
        return None

    print(f"\n{'='*60}")
    print("[SELF-CRITIQUE] Validating output...")

    issues = []

    pending = []
    for key in memory.keys("item:"):
        if key.endswith(":status") and memory.get(key) == "pending":
            parts = key.split(":")
            if len(parts) >= 2:
                pending.append(parts[1])

    if pending:
        for pid in pending:
            summary = memory.get(f"item:{pid}:summary", "?")
            issues.append(f"Missing ticket for item #{pid}: {summary}")

    extracted_count = len([k for k in memory.keys("item:") if k.endswith(":summary")])
    created_count = len(_created_tickets)
    failed_count = len(_failed_tickets)

    if extracted_count > 0 and created_count == 0 and failed_count == 0:
        issues.append(f"No tickets were created (extracted {extracted_count} items)")

    if _failed_tickets:
        issues.append(f"Failed to create tickets: {_failed_tickets}")

    if not issues:
        print(f"[CRITIQUE] No issues found. ({created_count} tickets created, {extracted_count} items extracted)")
    else:
        print(f"[CRITIQUE] Issues found ({len(issues)}):")
        for issue in issues:
            print(f"  • {issue}")

    return issues


# ============================================================
# MAIN
# ============================================================
def main():
    global _slack_blocks, CFG

    parser = argparse.ArgumentParser(description="Meeting Transcript -> Jira + Slack Agent")
    parser.add_argument("transcript", help="Path to the transcript text file")
    parser.add_argument("--no-critique", action="store_true", help="Skip the self-critique pass")
    args = parser.parse_args()

    tpath = Path(args.transcript)
    if not tpath.exists():
        print(f"[ERROR] File not found: {tpath}")
        sys.exit(1)

    CFG = load_config()

    if args.no_critique:
        CFG["self_critique"] = False

    transcript_text = tpath.read_text(encoding="utf-8")
    content_hash = _content_md5(transcript_text)
    file_path_hash = _file_path_hash(tpath)
    if check_idempotency(content_hash, file_path_hash):
        return

    print(f"[INFO] Transcript: {tpath}")
    print(f"[INFO] Model: {CFG['model']}")
    print(f"[INFO] Jira base: {CFG['jira_base']}")
    print(f"[INFO] Self-critique: {'ON' if CFG['self_critique'] else 'OFF'}")

    # ---- PHASE 1: Extract structured data ----
    success = extract_structured_data(CFG, transcript_text)
    if not success:
        print("[ERROR] Phase 1 (extraction) failed. Cannot continue.")
        sys.exit(1)

    # ---- PHASE 2: Resolve Jira users ----
    resolve_users(CFG)

    # ---- PHASE 3: Classify confidence + resolve deadlines ----
    classify_items_deterministically()

    # ---- PHASE 4: Per-item stateless calls ----
    process_items_stateless(CFG)
    print(f"\n[PHASE 4] Complete. Tickets: {_created_tickets}")

    # ---- PHASE 5: Build summary + post (fallback if not already done) ----
    det_summary = _build_deterministic_summary()
    print(f"[SUMMARY] Deterministic summary built ({len(det_summary)} chars)")
    if not _slack_blocks:
        _slack_blocks = build_slack_blocks_from_memory()
        print(f"[SLACK] Built summary with {len(_slack_blocks['blocks'])} blocks from memory")

    if CFG["self_critique"]:
        self_critique()

    actually_post_slack(CFG)

    print(f"\n{'='*60}")
    print(f"[DONE] Created tickets: {_created_tickets}")
    if _failed_tickets:
        print(f"[DONE] Failed tickets: {_failed_tickets}")
    if _slack_blocks:
        print("[DONE] Slack summary posted (or printed as fallback)")

    save_state(content_hash, _created_tickets)


if __name__ == "__main__":
    main()
