"""Sanitized parser only; never runs auth status or logs its raw output."""
import json

class AuthGateDenied(ValueError):pass


def _pairs(rows):
    out={}
    for key,value in rows:
        if key in out:raise ValueError()
        out[key]=value
    return out


def parse_auth_status(raw,returncode,expected_config='/auth'):
    try:
        if type(returncode) is not int or returncode!=0 or type(raw) is not bytes or len(raw)>16384:
            raise ValueError()
        if expected_config!='/auth':raise ValueError()
        def bad_constant(_):raise ValueError()
        value=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs,parse_constant=bad_constant)
        if type(value) is not dict or len(value)>32 or value.get('loggedIn') is not True or value.get('authMethod')!='claude.ai' or value.get('configDirectory')!=expected_config:
            raise ValueError()
        # Ignore and never return email, account IDs, tokens, or arbitrary fields.
        return {'claude_ai_auth_verified':True,'subscription_entitlement_verified':False,'config_directory_verified':True,'live_ready':False}
    except (ValueError,TypeError,UnicodeError,RecursionError):
        raise AuthGateDenied('subscription authentication not verified') from None


def native_environment():
    # No os.environ import/merge. Proxy URL absent until isolated pipe is verified.
    return {'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/home/unicore',
            'CLAUDE_CONFIG_DIR':'/auth','ENABLE_CLAUDEAI_MCP_SERVERS':'false'}


def managed_settings_plan():
    # Pure intended immutable settings, not evidence installed CLI has applied them.
    return {'forceLoginMethod':'claudeai','disableAllHooks':True,
            'disableClaudeAiConnectors':True}
