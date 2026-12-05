"""Bounded offline observation only. Never authorizes recovery or replay."""
from collections import Counter
import json
import re

class InspectionError(ValueError):
    pass

_STATUSES={'pending','running','completed','failed','cancelled','limited'}
_ACTIONS={'prepared','started','completed','closed_without_execution','unknown_acknowledged'}
_ATTEMPTS={'active','closed','superseded'}

def _identifier(value):
    if not isinstance(value,str) or re.fullmatch('[0-9a-f]{32}',value) is None:
        raise InspectionError('Office observation unavailable')
    return value

def _counts(rows,allowed):
    states=[row['state'] for row in rows]
    if any(not isinstance(s,str) or s not in allowed for s in states):
        raise InspectionError('Office observation unavailable')
    return dict(sorted(Counter(states).items()))

def project_snapshot(layout,session_id,snapshot):
    """Project validated saved data into fixed safe fields, not execution advice."""
    _identifier(session_id)
    if not 1<=len(snapshot)<=65:raise InspectionError('Office observation unavailable')
    ids=[_identifier(item['session']['id']) for item in snapshot]
    if len(set(ids))!=len(ids) or session_id not in ids:raise InspectionError('Office observation unavailable')
    parent=snapshot[ids.index(session_id)]
    row=parent['session']
    if row['parent_id'] is not None or row['root']!=str(layout.project):raise InspectionError('Office observation unavailable')
    scopes=[json.loads(e['payload']) for e in parent['events'] if e['kind']=='managed.scope']
    expected={'scope':'managed_content_copy_only','project':str(layout.project),'namespace_id':layout.namespace_id,'registry_sha256':layout.registry_sha256}
    if scopes!=[expected]:raise InspectionError('Office observation unavailable')
    result=[]
    for item in sorted(snapshot,key=lambda i:(i['session']['id']!=session_id,i['session']['id'])):
        row=item['session'];sid=row['id']
        if sid!=session_id and row['parent_id']!=session_id:raise InspectionError('Office observation unavailable')
        if not isinstance(row['status'],str) or row['status'] not in _STATUSES:raise InspectionError('Office observation unavailable')
        result.append({'id':sid,'role':'parent' if sid==session_id else 'child','saved_status':row['status'],
                       'actions':_counts(item['actions'],_ACTIONS),'attempts':_counts(item['attempts'],_ATTEMPTS)})
    return {'schema_version':1,'observed_only':True,'liveness':'unknown','external_outcomes':'unproven',
            'replay_authorized':False,'resume_eligibility':'not_evaluated','sessions':result,
            'notice':'Saved records are not proof of live workers, completed effects or cancellation. No action is authorized. Reconcile external effects separately; never retry unknown actions from this report.'}

def inspect_office(namespace,session_id):
    from .managed_workspace import open_managed_layout
    from .sessions import read_office_resume_snapshot, SessionStoreError
    try:
        _identifier(session_id)
        layout=open_managed_layout(namespace)
        snapshot=read_office_resume_snapshot(layout.state/'sessions.sqlite3',session_id)
        result=project_snapshot(layout,session_id,snapshot)
        layout.validate()
        return result
    except (ValueError,OSError,SessionStoreError,KeyError,TypeError,RecursionError):
        raise InspectionError('Office observation unavailable; saved state was not repaired or resumed') from None
