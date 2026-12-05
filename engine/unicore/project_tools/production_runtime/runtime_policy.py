"""Distinct immutable policies. Synthetic intentionally cannot represent OAuth readiness."""
import hashlib,json
from dataclasses import dataclass,field
@dataclass(frozen=True)
class ProductionPolicy:
 kind:str=field(default='production',init=False)
 @property
 def value(self):return {'disableAllHooks':True,'forceLoginMethod':'claudeai','disableClaudeAiConnectors':True,'permissions':{'defaultMode':'default','disableBypassPermissionsMode':'disable'}}
 @property
 def data(self):return (json.dumps(self.value,sort_keys=True,separators=(',',':'))+'\n').encode()
 @property
 def sha(self):return hashlib.sha256(self.data).hexdigest()
@dataclass(frozen=True)
class SyntheticPolicy(ProductionPolicy):
 kind:str=field(default='synthetic',init=False)
 @property
 def value(self):
  value=super().value;del value['forceLoginMethod'];return value

def policy_for_kind(kind):
 if kind=='production':return ProductionPolicy()
 if kind=='synthetic':return SyntheticPolicy()
 raise ValueError('unknown policy kind')
