"""Preparation-only recipes. No subprocess, network, login, credential or model I/O.

Commands are plans, not authorization. Applying network settings needs separate
owner confirmation. Inspect/recovery plans never infer identity from a name alone.
"""
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import re
import uuid

IMAGE = 'sha256:ecf79a65543eb81cc58e8a2c35cae080155e2ed05daf71dc0e65beab6b6e7d6b'
LABEL = 'org.unicore.auth-network-preparation'
LOGIN_HOSTS = frozenset(('claude.ai', 'platform.claude.com', 'claude.com'))
RUNTIME_HOSTS = frozenset(('api.anthropic.com', 'platform.claude.com'))
ID = re.compile(r'[a-f0-9]{64}')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class Recipe:
    attempt: str
    image: str = IMAGE

    def __post_init__(self):
        if type(self.attempt) is not str or str(uuid.UUID(self.attempt)) != self.attempt:
            raise ValueError('canonical attempt UUID required')
        if self.image != IMAGE:
            raise ValueError('only audited candidate image; auth suitability unverified')

    @property
    def prefix(self): return 'unicore-authprep-' + self.attempt

    def names(self):
        return {role: self.prefix + '-' + role for role in ('internal', 'egress', 'auth', 'native', 'gateway', 'worker', 'provision')}

    def label(self, role): return LABEL + '=' + self.attempt + ':' + role

    def preparation_plan(self):
        n = self.names()
        # BOTH bridge networks are new scoped objects. No default/global updates.
        return [
            ['network', 'create', '--driver', 'bridge', '--internal', '--ipv6=false',
             '--opt', 'com.docker.network.bridge.gateway_mode_ipv4=isolated',
             '--label', self.label('internal'), n['internal']],
            ['network', 'create', '--driver', 'bridge', '--ipv6=false',
             '--label', self.label('egress'), n['egress']],
            ['volume', 'create', '--driver', 'local', '--label', self.label('auth'), n['auth']],
        ]

    def controller_create_plan(self):
        n = self.names()
        # Volume ownership must first be initialized/verified by a separate
        # fixed no-network provisioning recipe. This command is NOT ready to run.
        return ['create', '--pull=never', '--name', n['native'], '--label', self.label('native'),
                '--network', n['internal'], '--read-only', '--user', '1001:1001',
                '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=64',
                '--memory=512m', '--cpus=1', '--ipc=private',
                '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m,mode=1777',
                '--tmpfs', '/home/unicore:rw,noexec,nosuid,size=16m,uid=1001,gid=1001,mode=700',
                '--mount', 'type=volume,source='+n['auth']+',target=/auth,volume-nocopy',
                '--workdir', '/tmp', '--entrypoint', '/usr/bin/env', self.image,
                '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=/home/unicore',
                'CLAUDE_CONFIG_DIR=/auth', 'ENABLE_CLAUDEAI_MCP_SERVERS=false',
                'HTTPS_PROXY=http://'+n['gateway']+':8080',
                'HTTP_PROXY=http://'+n['gateway']+':8080',
                'python3', '-I', '-u', '-c', 'import sys; sys.stdin.read()']

    def handoff_only(self):
        return dict(executable='/usr/local/bin/claude', arguments=['auth', 'login', '--claudeai'],
                    forceLoginMethod='claudeai', login_started=False,
                    auth_suitability='unverified', endpoint_policy=sorted(LOGIN_HOSTS),
                    ready=False, reason='Network approval, gateway enforcement, volume ownership and native image audit required')

    def manifest(self):
        return dict(version=1, attempt=self.attempt, image=self.image, names=self.names(),
                    network_commands=self.preparation_plan(), controller=self.controller_create_plan(),
                    gateway_implementation='not_implemented_not_ready',
                    auth_volume_empty_required=True, live_enabled=False)


def parse_connect(header, phase):
    """Pure strict policy check, not a complete HTTP proxy implementation."""
    if phase not in ('login', 'runtime') or type(header) is not bytes or len(header)>8192:
        raise ValueError('CONNECT policy input')
    try: text=header.decode('ascii')
    except UnicodeError: raise ValueError('ASCII required')
    if not text.endswith('\r\n\r\n') or '\0' in text:
        raise ValueError('complete bounded header required')
    lines=text[:-4].split('\r\n')
    if any(any(ord(c)<32 or ord(c)==127 for c in line) for line in lines):
        raise ValueError('HTTP control character')
    if len(lines)>32 or not lines:
        raise ValueError('header bound')
    match=re.fullmatch(r'CONNECT ([a-z0-9.-]+):443 HTTP/1\.1', lines[0])
    if not match: raise ValueError('only exact ASCII hostname HTTPS CONNECT')
    hostname=match.group(1)
    allowed=LOGIN_HOSTS if phase=='login' else RUNTIME_HOSTS
    if hostname not in allowed: raise ValueError('destination denied')
    seen=set()
    for line in lines[1:]:
        key,sep,value=line.partition(':')
        if not sep or not re.fullmatch(r'[A-Za-z-]+',key) or key.lower() in seen:
            raise ValueError('invalid/duplicate header')
        seen.add(key.lower())
        if key.lower()=='host':
            if value.strip(' ')!=hostname+':443':raise ValueError('Host mismatch')
        elif key.lower()=='proxy-connection':
            if value.strip(' ')!='close':raise ValueError('unsupported proxy connection')
        else:raise ValueError('unexpected proxy header')
    if 'host' not in seen: raise ValueError('exact Host required')
    return hostname,443


def validated_ips(addresses):
    """Validate once, then connect to that numeric address without re-resolution."""
    if type(addresses) is not list or not 1<=len(addresses)<=16:
        raise ValueError('DNS answer bound')
    out=[]
    for raw in addresses:
        if type(raw) is not str or '%' in raw: raise ValueError('IP type/zone')
        ip=ipaddress.ip_address(raw)
        if ip.version!=4 or not ip.is_global or ip.is_reserved or ip.is_multicast or ip.is_unspecified or getattr(ip,'ipv4_mapped',None):
            raise ValueError('non-public/mapped target denied')
        out.append(str(ip))
    return tuple(out)


def inspect_network(recipe, role, observed):
    if role not in ('internal','egress') or type(observed) is not dict:
        return False
    options=observed.get('Options');labels=observed.get('Labels')
    if type(options) is not dict or type(labels) is not dict: return False
    required=dict(Name=recipe.names()[role], Driver='bridge', Scope='local',
                  Internal=role=='internal', EnableIPv6=False)
    if any(type(observed.get(k)) is not type(v) or observed[k]!=v for k,v in required.items()): return False
    if labels.get(LABEL)!=recipe.attempt+':'+role: return False
    if not isinstance(observed.get('Id'),str) or not ID.fullmatch(observed['Id']): return False
    if role=='internal' and options.get('com.docker.network.bridge.gateway_mode_ipv4')!='isolated':return False
    return True


def recovery_plan(recipe, record, observed):
    """Strict identity-bound, side-effect-free cleanup plan; no replay/start.

Unknown create stays uncertain. Discovery must independently verify exact label,
name, full ID, and recipe before constructing a new record. Never delete auth
volume automatically: future contents could be user credentials.
"""
    keys={'version','attempt','recipe_digest','role','phase','id'}
    if type(record) is not dict or set(record)!=keys: raise ValueError('record schema')
    if type(record['version']) is not int or record['version']!=1 or record['attempt']!=recipe.attempt or record['recipe_digest']!=digest(recipe.manifest()):raise ValueError('record identity')
    role=record['role'];phase=record['phase'];ident=record['id']
    if role not in ('internal','egress','auth','native','gateway','worker','provision') or phase not in ('intent','creating','created','start_requested','removing','retired'):raise ValueError('record phase')
    if ident is not None and (type(ident) is not str or not ID.fullmatch(ident)):raise ValueError('record ID')
    if phase in ('created','start_requested','removing') and ident is None:raise ValueError('missing ID')
    if observed is None:return {'status':'absence_unverified','commands':[]}
    if observed=={'inventory_ok':True,'absent_ids':[ident],'absent_names':[recipe.names()[role]]} and ident is not None:
        return {'status':'retired_confirmed','commands':[]}
    if type(observed) is not dict or observed.get('Id')!=ident or ident is None:return {'status':'identity_uncertain','commands':[]}
    if role in ('internal','egress'):
        if not inspect_network(recipe,role,observed) or observed.get('Containers')!={}:return {'status':'identity_or_membership_uncertain','commands':[]}
        return {'status':'cleanup_planned','commands':[['network','rm',ident]]}
    # A volume ID is not interchangeable with Docker's named-volume identity.
    # Container full inspect recipe validation is a prerequisite not implemented here.
    return {'status':'retain_auth' if role=='auth' else 'inspect_validator_required','commands':[]}
