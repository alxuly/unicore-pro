"""Plan-only mode (/plan): the agent may read and search, then presents a plan; nothing else runs.

It is an overlay checked by the engine before any tool runs (built-in, extension, auto-edit or executor path).
It never changes allow flags, approvals or the auto-edit grant, so leaving it restores exactly what was there.
It lives in memory for this run of the interface; a resumed session starts outside plan mode.
"""
import json

# Tools that only read: everything else (writes, commands, web, memory, office, stopping jobs) is refused.
READ_ONLY = frozenset(('read_file', 'read_file_chunk', 'list_files', 'search_files', 'update_plan',
                       'read_tool_history', 'command_output', 'skill_view', 'unicore_help', 'session_search', 'memory_search'))

INSTRUCTION = ('Plan mode is on: the person wants a plan before any change. Read and search the project as needed, '
               'then present a concise, numbered plan (files to change, the changes, how to verify) and stop. '
               'Do not write files, run commands or use the web: those tools are refused until the person leaves '
               'plan mode with /plan.')

ON_NOTICE = ('Режим плана включён: агент только читает и ищет, затем предлагает план. Правки, команды и веб '
             'запрещены. /plan — выключить.')
OFF_NOTICE = 'Режим плана выключен: разрешения те же, что были до него.'


def refusal(name):
    """JSON tool result for a refused call, or None when the tool may run."""
    if name in READ_ONLY:
        return None
    return json.dumps({'ok': False, 'error': {'code': 'plan_mode', 'message': (
        'Plan mode: %s is refused; only reading and searching are allowed. Present your plan to the person and '
        'stop; they leave plan mode (/plan) to let you carry it out.' % name)}})


def toggle(agent):
    """Switch the agent's plan mode between turns; returns the notice for the person."""
    setter = getattr(agent, 'set_plan_mode', None)
    if not callable(setter):
        raise ValueError('Режим плана недоступен для выбранного исполнителя.')
    on = not getattr(agent, 'plan_mode', False)
    setter(on)
    return ON_NOTICE if on else OFF_NOTICE
