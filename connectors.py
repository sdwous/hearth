"""Connector adapters for Hearth.

Design rule (the whole point of Sprites connectors): NO provider API key ever
lives inside the Sprite. Calls go to the Sprites gateway URL, which injects
credentials server-side. This process therefore sends *no* Authorization
header and reads *no* key from the environment.

Env config:
  HEARTH_OPENROUTER_GATEWAY_URL  full gateway chat-completions URL, e.g.
      https://api.sprites.dev/v1/gateway/openrouter/<connection_id>/v1/chat/completions
  HEARTH_MODEL                   model id (default: a cheap/free-tier model)
  HEARTH_DAILY_TOKEN_CAP         hard cap on estimated tokens/day (default 20000)
"""
import json
import os
import urllib.request
import urllib.error

# Free-tier models only: the managed connector on a no-card plan carries $0
# prepaid credit, so paid models 403. Free models pass through the gateway
# at $0; several are listed because free upstreams rate-limit independently.
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
FALLBACK_MODELS = [
    "google/gemma-4-31b-it:free",
    "z-ai/glm-5.3:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "liquid/lfm-3-1.7b:free",
]


class ConnectorNotConfigured(Exception):
    pass


class OpenRouterGateway:
    """LLM access through the Sprites connector gateway (key stays outside)."""

    name = "openrouter"

    def __init__(self):
        self.url = os.environ.get("HEARTH_OPENROUTER_GATEWAY_URL", "").strip()
        self.model = os.environ.get("HEARTH_MODEL", DEFAULT_MODEL)
        self.daily_token_cap = int(os.environ.get("HEARTH_DAILY_TOKEN_CAP", "20000"))
        self.tokens_used_today = 0

    @property
    def configured(self):
        return bool(self.url)

    def describe(self):
        return {
            "name": self.name,
            "configured": self.configured,
            "model": self.model if self.configured else None,
            "auth": "none in Sprite — gateway injects credentials server-side",
            "daily_token_cap": self.daily_token_cap,
            "tokens_used_today": self.tokens_used_today,
        }

    def chat(self, messages, max_tokens=300):
        """Return assistant text, or raise ConnectorNotConfigured / RuntimeError."""
        if not self.configured:
            raise ConnectorNotConfigured("gateway URL not set; using offline planner")
        est = sum(len(m.get("content", "")) for m in messages) // 4 + max_tokens
        if self.tokens_used_today + est > self.daily_token_cap:
            raise RuntimeError("daily token cap reached; using offline planner")
        last_exc = None
        for model in [self.model] + [m for m in FALLBACK_MODELS if m != self.model]:
            payload = json.dumps({
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": 0.3,
            }).encode()
            req = urllib.request.Request(
                self.url, data=payload, method="POST",
                headers={"Content-Type": "application/json"},  # deliberately no Authorization
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode())
            except Exception as exc:  # free upstream rate-limited/down: next model
                last_exc = exc
                continue
            usage = data.get("usage") or {}
            self.tokens_used_today += int(usage.get("total_tokens") or est)
            self.model = model  # stick with the model that answered
            return data["choices"][0]["message"]["content"].strip()
        raise RuntimeError(f"all gateway models failed: {last_exc}")


class PartnerConnector:
    """Interface for daily Hack-mas partner connectors (bolt-on in <2h).

    A partner adapter only needs: name, env var holding its *gateway* URL,
    describe(), and one verb method. Keys never enter the Sprite.
    """

    name = "partner"
    env_var = "HEARTH_PARTNER_GATEWAY_URL"
    capability = ""

    def __init__(self):
        self.url = os.environ.get(self.env_var, "").strip()

    @property
    def configured(self):
        return bool(self.url)

    def describe(self):
        return {"name": self.name, "configured": self.configured,
                "capability": self.capability, "env_var": self.env_var,
                "auth": "none in Sprite — gateway injects credentials server-side"}

    def call(self, path, payload):
        if not self.configured:
            raise ConnectorNotConfigured(f"{self.name} gateway URL ({self.env_var}) not set")
        req = urllib.request.Request(
            self.url.rstrip("/") + "/" + path.lstrip("/"),
            data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())


class BoxConnector(PartnerConnector):
    name, env_var = "box", "HEARTH_BOX_GATEWAY_URL"
    capability = "store/fetch agent artifacts and documents in Box"


class PineconeConnector(PartnerConnector):
    name, env_var = "pinecone", "HEARTH_PINECONE_GATEWAY_URL"
    capability = "semantic recall over long-term memory (vector search)"


class WorkOSConnector(PartnerConnector):
    name, env_var = "workos", "HEARTH_WORKOS_GATEWAY_URL"
    capability = "owner sign-in / SSO so only the owner can approve actions"


class DeepgramConnector(PartnerConnector):
    name, env_var = "deepgram", "HEARTH_DEEPGRAM_GATEWAY_URL"
    capability = "voice notes -> text tasks and spoken morning briefing"


PARTNER_CONNECTORS = [BoxConnector, PineconeConnector, WorkOSConnector, DeepgramConnector]
