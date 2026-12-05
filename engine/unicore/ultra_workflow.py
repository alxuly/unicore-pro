"""Workflow roles of office executors and the main agent's workflow discipline.

The person turns on ultra once (/mode ultra, the office dialog's A, or the full-screen default when executors are
available). Then delegate_tasks is offered in every turn and the main agent decides per task whether a workflow
of parallel executors is worth it. An executor has a role:

- explore: read-only investigation of one area or question; findings with file:line evidence; no patch.
- implement: changes files in its own copy and returns a patch (the behaviour before roles).
- verify: independent read-only review of one implementer's patch, or of the current project, against the
  acceptance criteria; may run commands only when the session itself allows commands; ends with a verdict.

Read-only roles are enforced by the executor's tools (ReadOnlyTools), not by the prompt: no write tools exist for
them and no approval callback is passed, whatever the session's permissions are.
"""
import json
import re

from .tools import ToolExecutor

ROLES = ('explore', 'implement', 'verify')
READ_ONLY = ('explore', 'verify')

# Per-turn caps of the main agent's delegation (UltraCoordinator turn_budget). Overridable on the command line.
DEFAULT_CHILDREN_PER_TURN = 12
DEFAULT_ROUNDS_PER_TURN = 6


class ReadOnlyTools(ToolExecutor):
    """An executor's tools without writes. run_command works only for a verifier in a session that allows commands.

    The refused tools stay in the schema (a model that calls one anyway would otherwise end its run with
    "unknown tool"): their calls get a JSON refusal and the executor continues. No approval callback exists here,
    so no permission can be granted whatever the session allows.
    """
    REFUSED = ('edit_file', 'write_file', 'run_command')

    def __init__(self, root, *, commands=False, role='explore', artifacts=None, cancel_event=None):
        super().__init__(root, allow_write=False, allow_command=bool(commands), approve=None,
                         artifacts=artifacts, cancel_event=cancel_event)
        self.role = 'verifier' if role == 'verify' else 'explorer'
        for name in self.REFUSED:
            if name == 'run_command' and commands:
                continue
            schema, handler = self._tools[name]
            schema['function']['description'] = ('Not available to you: you are a read-only ' + self.role +
                                                 '. A call is refused; report findings instead.')
            self._tools[name] = (schema, handler)

    def refused(self, name):
        return name in ('edit_file', 'write_file') or (name == 'run_command' and not self.allow_command)

    def execute(self, name, arguments, *, _autonomy=None):
        if self.refused(name):
            return json.dumps({'ok': False, 'error': {'code': 'read_only_role', 'message':
                'You are an ' + self.role + ': report findings; do not change files.' if self.role == 'explorer' else
                'You are a ' + self.role + ': report findings; do not change files.'}})
        return super().execute(name, arguments, _autonomy=None)


EXPLORE_ROLE = ('[Role from [unicore], not written by the person: explorer. Investigate only; you have read-only '
                'tools and must not try to change files. Answer the question below for the main agent: report concise '
                'findings, each with file:line evidence, and say plainly what you could not establish.]')
VERIFY_ROLE = ('[Role from [unicore], not written by the person: independent verifier. Review, do not fix: you have '
               'read-only tools. {subject} Check every acceptance criterion against the files{commands}. For each '
               'criterion give the evidence (file:line or command output). End with exactly one last line: '
               '"VERDICT: PASS" if every criterion is met, otherwise "VERDICT: FAIL".]')
VERIFY_PATCH = ('This copy of the project already contains the change under review (paths: {paths}); the implementer '
                'was asked: {goal}')
VERIFY_PROJECT = 'This copy is the current state of the project, including changes already integrated.'


def role_prompt(role, prompt, *, commands=False, review=None):
    """The executor's first message for a role. implement is unchanged (the r14 goal, as before roles)."""
    if role == 'explore':
        return EXPLORE_ROLE + '\n\n' + prompt
    if role == 'verify':
        if review is not None:
            paths = ', '.join(review.get('paths') or []) or 'none'
            subject = VERIFY_PATCH.format(paths=paths[:2000], goal=' '.join(str(review.get('goal', '')).split())[:2000])
        else:
            subject = VERIFY_PROJECT
        tail = ', and run the project\'s tests when they exist' if commands else ' (commands are not allowed here)'
        return VERIFY_ROLE.format(subject=subject, commands=tail) + '\n\n' + prompt
    return prompt


_VERDICT = re.compile(r'VERDICT:\s*\**\s*(PASS|FAIL)\b', re.IGNORECASE)


def verdict(summary):
    """'pass', 'fail' or 'none' from the verifier's final answer. Any FAIL wins: a later PASS line cannot
    overturn a FAIL the same verifier reported (contradictory answers are not an acceptance)."""
    found = {v.lower() for v in _VERDICT.findall(summary if isinstance(summary, str) else '')}
    return 'fail' if 'fail' in found else ('pass' if 'pass' in found else 'none')


ULTRA_HEAD = ('Ultra is on: the person turned it on once. delegate_tasks is available in every turn and nobody is '
              'asked per task: you decide yourself whether a workflow of parallel executors is worth it.')
MULTI_HEAD = 'The office is on: delegate_tasks is available.'

WORKFLOW = '''
# Office workflow
{head}
- Decide first. No workflow for questions, explanations, small or single-file edits, or steps that depend on each other: say so in one line and do the task yourself. A workflow pays off when the task has two or more substantial independent parts or needs a broad look at unfamiliar code. Several new modules or files that each come with their own tests or docs are such parts: run them as parallel implement lanes, do not write them one after another yourself.
- Roles in delegate_tasks: "explore" investigates one area or question read-only and reports findings with file:line evidence; "implement" changes files in its own copy and returns a patch; "verify" independently reviews one implementer's patch (review: its session_id) or, without review, the current project, against acceptance criteria, and ends with VERDICT: PASS or FAIL. Explore and verify return no patch and cannot be integrated. Give each task a short lane name (e.g. "src/api") for the person.
- Unfamiliar code: first run explorers in parallel, one area or question each.
- Then plan implementation lanes on disjoint files, each with a self-contained goal and acceptance criteria, and run the implementers in parallel in one delegate_tasks call.
- inspect_child each patch, then run a verifier on it before integration (or one verifier on the project after integration). integrate_child only patches that inspection and the verifier accept; a failed verdict blocks integration of that patch.
- Finish with your own check (read the result, run tests when allowed) and a short report: lanes, their results, what was verified.
- Stop rule: if lanes duplicate each other or bring no new evidence, stop delegating and finish alone. routing_status shows this turn's budget; when it is spent, finish alone.
'''

WORKFLOW_COMPACT = '''
# Office workflow
{head}
- No workflow for questions or small/sequential tasks (say so in one line). Several new modules each with its own tests are parallel lanes. Otherwise: explorers (role "explore", read-only, file:line findings) in parallel for unfamiliar code; implementers (role "implement") on disjoint files with acceptance criteria, in parallel; inspect_child each patch; a verifier (role "verify", review: session_id) before integrate_child; integrate only accepted patches; your own check and a short report of lanes. Stop delegating when lanes duplicate work or the routing_status budget is spent.
'''


def workflow_note(*, ultra, context_window=None):
    from .prompts import COMPACT_BELOW, MINIMAL_BELOW
    window = context_window if isinstance(context_window, int) and not isinstance(context_window, bool) else None
    if window is not None and window < MINIMAL_BELOW:
        return None
    text = WORKFLOW_COMPACT if window is not None and window < COMPACT_BELOW else WORKFLOW
    return text.replace('{head}', ULTRA_HEAD if ultra else MULTI_HEAD).strip()


TURN_HINT = ('[unicore · ultra] Before the first tool call, decide: if this request has two or more substantial '
             'independent parts (for example several new modules, each with its own tests), your first call is '
             'delegate_tasks with one implement lane per part on disjoint files. Writing those files yourself, even '
             'with parallel tool calls, is not a workflow. Otherwise do it alone without mentioning this.')


def with_turn_hint(messages):
    """Request view only: the hint goes after the person's latest message of a fresh turn, never into the store."""
    if not messages or messages[-1].get('role') != 'user' or not isinstance(messages[-1].get('content'), str):
        return messages
    last = dict(messages[-1], content=messages[-1]['content'] + '\n\n' + TURN_HINT)
    return list(messages[:-1]) + [last]

