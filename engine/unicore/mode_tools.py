"""Mode-gated tool facade shared by CLI and attempt contract validation."""
import json



# 2.12: the office is called Workflow and ultra is Pro; the old words keep working.
MODE_NAMES = {'workflow': 'multi', 'воркфлоу': 'multi', 'office': 'multi', 'офис': 'multi', 'multi': 'multi',
              'pro': 'ultra', 'про': 'ultra', 'ultra': 'ultra', 'ультра': 'ultra',
              'single': 'single', 'один': 'single', 'auto': 'auto', 'авто': 'auto'}


def mode_name(word):
    """The internal mode for what the person typed (/mode workflow → multi, /mode pro → ultra)."""
    text = str(word or '').strip()
    return MODE_NAMES.get(text.lower(), text)


class ModeTools:
    """Capability gate, changed only between completed interactive turns."""
    MULTI_TOOLS = frozenset(("delegate_tasks", "inspect_child", "verify_child", "integrate_child", "ask_expert", "office_open"))

    def __init__(self, executor, available=False):
        self.executor = executor
        self.available = available
        self.mode = "multi" if available else "single"
        self._ultra = False   # only without an ExecutionPolicy (the policy owns it otherwise)

    def validate_mode(self, mode):
        if mode not in ("single", "multi"):
            raise ValueError("Режим: single или multi.")
        if mode == "multi" and not self.available:
            raise ValueError("Multi недоступен в этом запуске. Используйте --ultra или профиль Office; ресурсы не запускаются автоматически.")

    def set_mode(self, mode):
        mode = mode_name(mode)
        policy = getattr(self, "policy", None)
        if policy is not None:
            return policy.select(mode)
        self.validate_mode("multi" if mode == "ultra" else mode)
        self.mode, self._ultra = ("multi", True) if mode == "ultra" else (mode, False)

    @property
    def ultra(self):
        """The person turned on "the agent decides" once: delegation in every turn, no per-task dialog."""
        policy = getattr(self, "policy", None)
        if policy is not None:
            return bool(getattr(policy, "ultra", False))
        return self._ultra and self.mode == "multi"

    def request_note(self, profile=None):
        """Model-facing workflow guidance for this mode, appended to the request's system prompt; never stored."""
        from .host_office import note as office_note
        office = office_note()
        base = self._workflow_note(profile)
        return '\n\n'.join(part for part in (base, office) if part) or None

    def _workflow_note(self, profile=None):
        if self.mode != "multi" or not any(schema["function"]["name"] == "delegate_tasks" for schema in self.executor.schemas()):
            return None
        from .ultra_workflow import workflow_note
        window = profile.get("context_window") if isinstance(profile, dict) else getattr(profile, "context_window", None)
        return workflow_note(ultra=self.ultra, context_window=window)

    def turn_hint(self, messages):
        """Ultra only: a short decision prompt after the person's request (ultra_workflow.with_turn_hint)."""
        if not self.ultra or self._workflow_note() is None:
            return messages
        from .ultra_workflow import with_turn_hint
        return with_turn_hint(messages)

    def auto_route(self, prompt, schemas):
        """Ultra with /ultra auto on: a synthetic first step with delegate_tasks for a clearly parallel request
        (ultra_router.py), or None — the model decides."""
        router = getattr(self, "router", None)
        if router is None or self.mode != "multi":
            return None
        return router.route(prompt, schemas, ultra=self.ultra)

    def schemas(self):
        return [schema for schema in self.executor.schemas()
                if self.mode == "multi" or schema["function"]["name"] not in self.MULTI_TOOLS]

    def _allowed(self, items):
        return [schema for schema in items if self.mode == "multi" or schema["function"]["name"] not in self.MULTI_TOOLS]

    def deferred_schemas(self):
        inner = getattr(self.executor, "deferred_schemas", None)
        return self._allowed(inner()) if callable(inner) else []

    def all_schemas(self):
        inner = getattr(self.executor, "all_schemas", None)
        return self._allowed(inner() if callable(inner) else self.executor.schemas())

    def mark_loaded(self, names):
        inner = getattr(self.executor, "mark_loaded", None)
        if callable(inner):
            inner(names)

    def held(self, name):
        """JSON refusal while the person is being asked about the office (execution_policy.py), else None."""
        policy = getattr(self, "policy", None)
        return policy.held(name) if policy is not None else None

    def execute(self, name, arguments):
        if self.mode == "single" and name in self.MULTI_TOOLS:
            return json.dumps({"ok": False, "error": {"code": "mode_disabled", "message": "Tool requires multi mode"}})
        return self.executor.execute(name, arguments)


