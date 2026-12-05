"""Exactly two issued Office wrappers, never a generic adapter registry.

Guard checks perform authenticated read GETs. Only captured model POST requests
are fenced by the engine. All secrets/tokens remain transient and opaque.
"""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import threading
import weakref
from . import managed_office as office
from . import model_binding as models
from .config import ModelProfile
from .managed_workspace import ManagedLayout
from . import provider as transport


class _ManagedProvider:
    __slots__ = ('__weakref__',)
    def complete(self,messages,tools,on_text=None):
        token=prepare_guarded_request(self,messages,tools)
        try:return complete_guarded_request(self,token,on_text)
        finally:discard_guarded_request(token)


class _HostProvider:
    __slots__ = ('__weakref__',)
    def complete(self,messages,tools,on_text=None):
        token=prepare_guarded_request(self,messages,tools)
        try:return complete_guarded_request(self,token,on_text)
        finally:discard_guarded_request(token)


class _Token:
    __slots__ = ('__weakref__',)


@dataclass(frozen=True,repr=False)
class _Entry:
    contract: object
    binding: object
    profile: object
    backend: object
    structure: str
    backend_binding: tuple


_ISSUED=weakref.WeakKeyDictionary()
_TOKENS=weakref.WeakKeyDictionary()
_LOCK=threading.RLock()
_WRAPPERS=(_ManagedProvider,_HostProvider)
_COMPLETE_PINS=tuple(cls.complete for cls in _WRAPPERS)
_OFFICE_PINS=dict(office._GUARDED_METHOD_PINS)
_MODEL_PINS=dict(models._GUARDED_METHOD_PINS)
_CATALOG_PIN=models._GUARDED_CATALOG_PIN
_LAYOUT_PINS=dict(office._GUARDED_LAYOUT_PINS)
_OFFICE_DESCRIPTORS=dict(office._GUARDED_DESCRIPTOR_PINS)
_MODEL_DESCRIPTORS=dict(models._GUARDED_DESCRIPTOR_PINS)


def _fail():raise transport.ProviderError('Guarded provider binding changed or is unavailable')


def _structure(contract,binding,profile):
    if type(contract) is not office.ManagedOfficeContract or type(contract.layout) is not ManagedLayout or type(profile) is not ModelProfile:_fail()
    if binding is not None and (type(binding) is not models.HostBinding or binding.office_contract is not contract):_fail()
    def path(value):
        if isinstance(value,Path):return str(value)
        raise TypeError('Invalid guarded structure')
    return json.dumps({'contract':asdict(contract),'binding':None if binding is None else {'catalog_json':binding.catalog_json,'selected_routes':binding.selected_routes},'profile':asdict(profile)},default=path,sort_keys=True,separators=(',',':'),allow_nan=False)


def _methods(instance,cls,pins):
    return type(instance) is cls and all(getattr(cls,name,None) is fn and getattr(getattr(instance,name,None),'__func__',None) is fn for name,fn in pins.items())


def _check(provider,entry):
    if type(provider) not in _WRAPPERS:_fail()
    with _LOCK:
        if _ISSUED.get(provider) is not entry:_fail()
    index=_WRAPPERS.index(type(provider))
    if getattr(type(provider),'complete',None) is not _COMPLETE_PINS[index]:_fail()
    if not _methods(entry.contract,office.ManagedOfficeContract,_OFFICE_PINS):_fail()
    if not _methods(entry.contract.layout,ManagedLayout,_LAYOUT_PINS):_fail()
    if any(office.ManagedOfficeContract.__dict__.get(name) is not fn for name,fn in _OFFICE_DESCRIPTORS.items()):_fail()
    if entry.binding is not None and any(models.HostBinding.__dict__.get(name) is not fn for name,fn in _MODEL_DESCRIPTORS.items()):_fail()
    if entry.binding is not None and (not _methods(entry.binding,models.HostBinding,_MODEL_PINS) or models._catalog is not _CATALOG_PIN):_fail()
    if _structure(entry.contract,entry.binding,entry.profile)!=entry.structure:_fail()
    if not transport._trusted_builtin(entry.backend):_fail()
    now=transport._request_binding(entry.backend);old=entry.backend_binding
    if now[:3]!=old[:3] or now[3] is not old[3] or now[4] is not old[4]:_fail()
    entry.backend._check_cancelled()


def _credentials(entry):
    names=tuple(dict.fromkeys((office.WORKING_KEY,office.EXPERT_KEY,entry.profile.api_key_env)))
    values=[]
    for name in names:
        value=os.environ.get(name)
        if not name or not isinstance(value,str) or not value or len(value)>8192 or any(ord(c)<33 or ord(c)>126 for c in value):
            raise transport.ProviderError('Managed Office router credential is unavailable')
        values.append((name,value))
    return tuple(values)


def _auth_same(entry,auth):
    if _credentials(entry)!=auth:raise transport.ProviderError('Guarded provider credentials changed')


def _guard(provider,entry,auth):
    _check(provider,entry);_auth_same(entry,auth)
    keys=dict(auth);pair=(keys[office.WORKING_KEY],keys[office.EXPERT_KEY])
    if entry.binding is None:
        entry.contract.validate(_credentials=pair,_cancel_event=entry.backend.cancel_event)
    else:
        current=entry.binding._current(_credentials=pair,_cancel_event=entry.backend.cancel_event)
        entry.binding._eligible(current,entry.profile.model)
    _check(provider,entry);_auth_same(entry,auth)


def _issue(contract,binding,profile,cancel_event,semaphore):
    if not _methods(contract,office.ManagedOfficeContract,_OFFICE_PINS):_fail()
    if binding is not None and (not _methods(binding,models.HostBinding,_MODEL_PINS) or models._catalog is not _CATALOG_PIN):_fail()
    permitted=(contract.profile,*(ModelProfile(**json.loads(raw)) for _,raw in contract.helpers))
    if contract.session_id is None or type(profile) is not ModelProfile or profile not in permitted:_fail()
    backend=transport.ChatCompletionsProvider(profile,cancel_event,semaphore,office_generation=contract.generation,
        **({'catalog_generation':binding.catalog_generation} if binding is not None else {}))
    entry=_Entry(contract,binding,profile,backend,_structure(contract,binding,profile),transport._request_binding(backend))
    result=object.__new__(_HostProvider if binding is not None else _ManagedProvider)
    with _LOCK:_ISSUED[result]=entry
    _check(result,entry)
    return result


def make_managed_provider(contract,profile,cancel_event=None,semaphore=None):
    return _issue(contract,None,profile,cancel_event,semaphore)


def make_host_provider(binding,profile,cancel_event=None,semaphore=None):
    if type(binding) is not models.HostBinding:_fail()
    return _issue(binding.office_contract,binding,profile,cancel_event,semaphore)


def prepare_guarded_request(provider,messages,tools):
    if type(provider) not in _WRAPPERS:return None
    with _LOCK:entry=_ISSUED.get(provider)
    if entry is None:_fail()
    _check(provider,entry);auth=_credentials(entry)
    _guard(provider,entry,auth)
    inner=None
    try:
        inner=transport.prepare_builtin_bound_request(entry.backend,messages,tools,key_name=entry.profile.api_key_env,key_value=dict(auth)[entry.profile.api_key_env])
        _check(provider,entry);_auth_same(entry,auth)
        token=_Token()
        with _LOCK:_TOKENS[token]=(provider,entry,auth,inner)
        return token
    except BaseException:
        transport.discard_builtin_request(inner)
        raise


def complete_guarded_request(provider,token,on_text=None):
    if type(token) is not _Token:_fail()
    with _LOCK:saved=_TOKENS.pop(token,None)
    if saved is None:_fail()
    expected,entry,auth,inner=saved
    try:
        if expected is not provider:_fail()
        _guard(provider,entry,auth)
        def checked_text(chunk):
            if on_text is not None:on_text(chunk)
            _check(provider,entry);_auth_same(entry,auth)
        result=transport.complete_builtin_request(entry.backend,inner,checked_text)
        _guard(provider,entry,auth)
        return result
    finally:transport.discard_builtin_request(inner)


def discard_guarded_request(token):
    if type(token) is not _Token:return
    with _LOCK:saved=_TOKENS.pop(token,None)
    if saved is not None:transport.discard_builtin_request(saved[3])
