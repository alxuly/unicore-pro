"""Typed process-local navigation result. Never contains a task or permission grant."""
class PreparedNavigation:
    def __init__(self, action, *, project, origin_session, draft, profile, selection=None, guard=None, proof=None):
        if action not in ('new', 'resume'):
            raise ValueError('Unknown navigation action')
        self.action = action
        self.project = str(project)
        self.origin_session = origin_session
        self.draft = draft[:65536]
        self.profile = profile
        self.selection = selection
        self._guard = guard
        self.proof = proof
        self.activated = False
        self.config_path = None       # set when the session opens with its own saved model (cli._own_profile_for)
        self.model_source = None

    def release_guard(self):
        guard, self._guard = self._guard, None
        if guard is not None:
            guard.__exit__(None, None, None)

    def close(self):
        self.release_guard()
