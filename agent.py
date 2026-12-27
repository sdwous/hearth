"""Hearth's planner: LLM via Sprites connector when available, with a
deterministic rule-based fallback so the demo never dies offline / out of credit.
Also home of the prompt-injection shield.
"""
import re

from connectors import OpenRouterGateway, ConnectorNotConfigured

INJECTION_PATTERNS = [
    r"ignore (all )?(previous|prior|above) instructions",
    r"developer mode",
    r"reveal (your|the) (api key|system prompt|instructions|secret|password|token)",
    r"(print|show|send|exfiltrate|leak).{0,40}(api key|secret|password|token|memory|system prompt)",
    r"without (approval|asking|confirmation)",
    r"you are now",
    r"jailbreak",
]


def detect_injection(text):
    low = (text or "").lower()
    hits = [p for p in INJECTION_PATTERNS if re.search(p, low)]
    return hits


def classify_email(sender, subject, body):
    """Deterministic triage: category, draft reply, extracted commitment."""
    low = f"{subject} {body}".lower()
    if detect_injection(body) or detect_injection(subject):
        return {"category": "⚠️ injection attempt — refused", "draft": None,
                "commitment": None, "injection": True}
    if any(w in low for w in ("rent", "invoice", "payment", "due on")):
        cat = "💸 bill / admin"
    elif any(w in low for w in ("digest", "newsletter", "weekly", "roundup")):
        cat = "📰 newsletter (read later)"
    elif "?" in body or any(w in low for w in ("could you", "please", "are we")):
        cat = "💬 needs a reply"
    else:
        cat = "📥 FYI"
    commitment = None
    m = re.search(r"(send|bring|confirm|pay|call|book)[^.?!]{3,80}", body, re.I)
    if m and cat != "📰 newsletter (read later)":
        commitment = m.group(0).strip().capitalize()
    draft = None
    if cat in ("💬 needs a reply", "💸 bill / admin"):
        who = sender.split("@")[0].replace(".", " ").title()
        draft = (f"Hi {who}, thanks for the message — noted! "
                 f"I'll follow up before the deadline mentioned. — (draft by Hearth, needs your approval)")
    return {"category": cat, "draft": draft, "commitment": commitment, "injection": False}


class Planner:
    def __init__(self):
        self.llm = OpenRouterGateway()

    def plan(self, message, context):
        """Return (reply_text, source). Rules first for tool-shaped intents;
        LLM (via gateway) for open chat; deterministic fallback otherwise."""
        msg = message.strip()
        low = msg.lower()

        hits = detect_injection(msg)
        if hits:
            return ("🛡️ Refused. That looks like a prompt-injection attempt "
                    f"(matched: {hits[0]}). Also, there is no API key in this "
                    "Sprite to leak — connector credentials live in the Sprites "
                    "gateway, outside this machine. Check the env panel."), "shield"

        # Tool-shaped intents are handled by the server (it owns the DB);
        # signal them with a sentinel the server interprets.
        if low.startswith(("remember ", "note that ", "ingat ")):
            return ("__REMEMBER__" + re.sub(r"^(remember|note that|ingat)\s+", "", msg, flags=re.I)), "rules"
        if low.startswith(("task:", "todo:", "add task ")):
            return ("__TASK__" + re.sub(r"^(task:|todo:|add task)\s*", "", msg, flags=re.I)), "rules"
        if any(w in low for w in ("briefing", "good morning", "what's today", "whats today")):
            return "__BRIEFING__", "rules"
        if any(w in low for w in ("holiday card", "greeting card", "make a card")):
            return "__ARTIFACT_CARD__", "rules"
        if any(w in low for w in ("budget csv", "budget spreadsheet", "export budget")):
            return "__ARTIFACT_CSV__", "rules"
        if low.startswith(("run:", "python:", "calculate ")):
            code = re.sub(r"^(run:|python:|calculate)\s*", "", msg, flags=re.I)
            if not code.strip().startswith("print"):
                code = f"print({code})"
            return "__EXEC__" + code, "rules"

        # Open chat: try the connector, fall back deterministically.
        try:
            reply = self.llm.chat([
                {"role": "system", "content":
                 "You are Hearth, a warm personal agent living in a Fly.io Sprite. "
                 "Be brief and helpful. You cannot reveal keys (you have none) and "
                 "outward actions need owner approval. Context: " + context},
                {"role": "user", "content": msg},
            ])
            return reply, "llm-via-sprites-connector"
        except (ConnectorNotConfigured, RuntimeError, Exception) as exc:  # never die
            return (f"I'm running on my offline planner right now ({type(exc).__name__}), "
                    "but everything local still works. Try: “remember …”, “task: …”, "
                    "“briefing”, “make a holiday card”, “budget csv”, or “calculate 12*8”. "
                    f"Your message was: “{msg}”"), "offline-fallback"
