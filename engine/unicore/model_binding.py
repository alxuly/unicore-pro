""
from dataclasses import dataclass,replace,asdict
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.request import Request,build_opener,ProxyHandler
from .managed_office import ManagedOfficeContract,WORKING_KEY,_endpoint,_NoRedirect
from .config import ModelProfile

MAX_CATALOG=256*1024

class ModelBindingError(ValueError):
    pass


def _json(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)


_ENV_CREDENTIAL = object()

def _catalog(contract, *, _working_key=_ENV_CREDENTIAL, _cancel_event=None):
    _endpoint(contract.profile.base_url)
    if _cancel_event is not None and _cancel_event.is_set():raise ModelBindingError('HOST catalog validation cancelled')
    key=os.environ.get(WORKING_KEY) if _working_key is _ENV_CREDENTIAL else _working_key
    if not isinstance(key,str) or not key or len(key)>8192 or any(ord(c)<33 or ord(c)>126 for c in key):
        raise ModelBindingError('HOST catalog credential is unavailable')
    request=Request(contract.profile.base_url+'/office/catalog',headers={'Authorization':'Bearer '+key},method='GET')
    try:
        with build_opener(ProxyHandler({}),_NoRedirect()).open(request,timeout=5) as response:
            if response.status!=200:raise ValueError('status')
            raw=response.read(MAX_CATALOG+1)
        if _cancel_event is not None and _cancel_event.is_set():raise ModelBindingError('HOST catalog validation cancelled')
        if len(raw)>MAX_CATALOG:raise ValueError('size')
        value=json.loads(raw)
        if not isinstance(value,dict) or set(value)!={'schema_version','source','protocol','owner_id','office_generation','catalog_generation','evidence','routes'}:raise ValueError('schema')
        if type(value['schema_version']) is not int or value['schema_version']!=1 or value['source']!='host' or value['protocol']!='chat_completions_compatible':raise ValueError('source')
        if value['owner_id']!=contract.owner_id or value['office_generation']!=contract.generation or not re.fullmatch('[0-9a-f]{64}',value['catalog_generation']):raise ValueError('binding')
        if value['evidence']!='authenticated_host_configuration_not_model_health':raise ValueError('evidence')
        rows=value['routes']
        if not isinstance(rows,list) or not 1<=len(rows)<=64:raise ValueError('routes')
        seen=set()
        for row in rows:
            if not isinstance(row,dict) or set(row)!={'route','role','configured_state','model_key','model_id','revision','eligibility','reason','evidence','runtime_identity'}:raise ValueError('row')
            if not isinstance(row['route'],str) or not re.fullmatch('[A-Za-z0-9_:-]{1,128}',row['route']) or row['route'] in seen:raise ValueError('route')
            seen.add(row['route'])
            if row['eligibility'] not in ('published_weights','unknown') or row['runtime_identity']!='not_attested':raise ValueError('eligibility')
            if row['eligibility']=='published_weights':
                evidence=row['evidence']
                if not isinstance(evidence,dict) or evidence.get('claim')!='published_weight_artifact_metadata_not_loaded_model_attestation' or not re.fullmatch('[0-9a-f]{64}',evidence.get('evidence_id','')):raise ValueError('proof')
                if not isinstance(row['model_id'],str) or not 0<len(row['model_id'])<=256 or not re.fullmatch('[0-9a-f]{40}',row['revision']):raise ValueError('model')
        actual=tuple((r['route'],r['role'],r['configured_state']) for r in rows)
        if actual!=contract.evidence_rows:raise ValueError('routes')
        return value
    except Exception:
        raise ModelBindingError('HOST catalog is unavailable or does not match its owner; no model request was sent') from None


@dataclass(frozen=True)
class HostBinding:
    office_contract:ManagedOfficeContract
    catalog_json:str
    selected_routes:tuple

    def __post_init__(self):
        if type(self.office_contract) is not ManagedOfficeContract or type(self.selected_routes) is not tuple:
            raise ModelBindingError('HOST binding requires its exact Office contract')
        self._selected_current()
        try:
            value=json.loads(self.catalog_json)
            if _json(value)!=self.catalog_json or len(self.catalog_json.encode())>MAX_CATALOG:
                raise ValueError('catalog')
        except (ValueError,TypeError,RecursionError):
            raise ModelBindingError('HOST binding catalog is invalid') from None

    def _selected_current(self):
        selected=self.office_contract.read_pinned(self.office_contract.office_path)['managed']['selected_routes']
        if tuple(selected)!=self.selected_routes or self.office_contract.profile.model not in self.selected_routes:
            raise ModelBindingError('HOST selected routes differ from the pinned Office contract')

    @property
    def catalog_generation(self):return json.loads(self.catalog_json)['catalog_generation']

    def identity(self):
        c=self.office_contract
        return {'schema_version':1,'source':'host','protocol':'chat_completions_compatible',
                'project':str(c.layout.project),'owner_id':c.owner_id,'office_generation':c.generation,
                'catalog_generation':self.catalog_generation,'namespace_id':c.layout.namespace_id,
                'registry_sha256':c.layout.registry_sha256,'launch_id':c.nonce,
                'profile_sha256':hashlib.sha256(_json(asdict(c.profile)).encode()).hexdigest(),
                'selected_routes':list(self.selected_routes)}

    def public_view(self):
        value=json.loads(self.catalog_json)
        row=next((r for r in value['routes'] if r['route']==self.office_contract.profile.model),None)
        eligible=lambda r:r is not None and r['eligibility']=='published_weights' and r['configured_state']=='ready'
        selected=[r for r in value['routes'] if r['route'] in self.selected_routes]
        return {'source':'host','protocol':'chat_completions_compatible','model':self.office_contract.profile.model,
                'evidence':'authenticated_host_configured_publication_metadata_not_runtime_attestation',
                'eligibility':row['eligibility'] if row else 'unknown',
                'reason':row['reason'] if row else 'route_unavailable',
                'published_model':row['model_id'] if row else None,
                'license_label':row['evidence'].get('license_label') if row and row['evidence'] else None,
                'lineage':row['evidence'].get('lineage') if row and row['evidence'] else None,
                'runtime_identity':'not_attested','selectable':eligible(row),
                'office_eligible':len(selected)==len(self.selected_routes) and all(eligible(r) for r in selected)}

    def _current(self, *, _credentials=None, _cancel_event=None):
        self.office_contract.validate(_credentials=_credentials,_cancel_event=_cancel_event)
        self._selected_current()
        current=_catalog(self.office_contract,_working_key=_ENV_CREDENTIAL if _credentials is None else _credentials[0],_cancel_event=_cancel_event)
        if _json(current)!=self.catalog_json:raise ModelBindingError('HOST catalog changed; no fallback or automatic refresh')
        self.office_contract.validate(_credentials=_credentials,_cancel_event=_cancel_event)
        return current

    def _eligible(self,current,route):
        row=next((r for r in current['routes'] if r['route']==route),None)
        if route not in self.selected_routes or row is None or row['eligibility']!='published_weights' or row['configured_state']!='ready':
            raise ModelBindingError('HOST selected route lacks current reviewed publication evidence; no fallback')

    def validate_current(self):
        self._eligible(self._current(),self.office_contract.profile.model)
        return self

    def validate_office_current(self):
        current=self._current()
        for route in self.selected_routes:self._eligible(current,route)
        return self

    def with_office_contract(self,claimed):
        if type(claimed) is not ManagedOfficeContract or claimed.session_id is None or claimed.binding!=self.office_contract.binding or claimed.profile!=self.office_contract.profile or claimed.file_hashes!=self.office_contract.file_hashes:
            raise ModelBindingError('HOST source cannot transfer to a different Office claim')
        result=replace(self,office_contract=claimed)
        result.validate_current()
        return result

    def provider_factory(self,profile,cancel_event=None,semaphore=None):
        c=self.office_contract
        permitted=(c.profile,*(ModelProfile(**json.loads(raw)) for _,raw in c.helpers))
        if c.session_id is None or profile not in permitted:raise ModelBindingError('HOST provider requires the exact claimed profile')
        from .guarded_preflight import make_host_provider
        return make_host_provider(self,profile,cancel_event,semaphore)


def load_host_binding(descriptor,profile,*,project,office_contract=None):
    if type(office_contract) is not ManagedOfficeContract:
        raise ModelBindingError('Strict HOST source requires an existing validated fresh Office contract')
    if profile!=office_contract.profile or Path(project).absolute()!=office_contract.layout.project:
        raise ModelBindingError('HOST source project or profile differs from its Office contract')
    office_contract.validate()
    selected=office_contract.read_pinned(office_contract.office_path)['managed']['selected_routes']
    value=_catalog(office_contract)
    binding=HostBinding(office_contract,_json(value),tuple(selected))
    if descriptor is not None and descriptor!=binding.identity():
        raise ModelBindingError('HOST source identity differs; no fallback')
    return binding

_GUARDED_METHOD_PINS = {name:getattr(HostBinding,name) for name in ('_current','_eligible','_selected_current','provider_factory')}
_GUARDED_CATALOG_PIN = _catalog

_GUARDED_DESCRIPTOR_PINS = {'catalog_generation':HostBinding.__dict__['catalog_generation']}
