"""Configure only the new instance through its authenticated dashboard API."""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = os.environ.get('ASTRBOT_API_URL', 'http://127.0.0.1:6186/api/v1')

DESKTOP_TOOLS = (
    'wechat_agent',
    'wechat_observe',
    'wechat_screenshot',
    'wechat_action',
    'wechat_listener_control',
)

ADMIN_API_TOOLS = (
    'api_ops_system_status',
    'api_ops_sub2_list_accounts',
    'api_ops_sub2_list_models',
    'api_ops_newapi_list_channels',
    'api_ops_newapi_check_channel',
    'api_ops_newapi_clear_channel_error',
    'api_ops_newapi_list_tokens',
    'api_ops_sub2_toggle_account',
    'api_ops_sub2_update_account',
    'api_ops_sub2_redeem_code',
    'api_ops_newapi_toggle_channel',
    'api_ops_newapi_update_channel',
    'api_ops_newapi_create_token',
    'api_ops_newapi_toggle_token',
)

PUBLIC_API_TOOLS = ('api_ops_public_status',)


def request(path, data=None, method=None, token=None, timeout=120, base_url=None):
    target_base = (base_url if base_url is not None else BASE).rstrip('/')
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(
        target_base + path,
        data=json.dumps(data, ensure_ascii=False).encode('utf-8') if data is not None else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        result = json.load(response)
    if result.get('status') != 'ok':
        raise RuntimeError(f'{path}: {result.get("message")}')
    return result.get('data')


def login(root=None, base_url=None):
    resolved_root = Path(root) if root is not None else ROOT
    c = json.loads((resolved_root / 'secrets/dashboard.json').read_text(encoding='utf-8'))
    return request(
        '/auth/login',
        {'username': c['username'], 'password': c['password']},
        base_url=base_url,
    )['token']


def validate_admin_persona(persona):
    if not isinstance(persona, dict):
        raise ValueError('persona.json must be a JSON object')
    if persona.get('persona_id') != '微信管家':
        raise ValueError(f"Unexpected admin persona_id: {persona.get('persona_id')!r}")
    system_prompt = persona.get('system_prompt')
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise ValueError('persona.json system_prompt must be a non-empty string')
    tools = persona.get('tools')
    if not isinstance(tools, list) or not all(isinstance(t, str) and bool(t.strip()) for t in tools):
        raise ValueError('persona.json tools must be a list of non-empty strings')
    if not isinstance(persona.get('skills'), list):
        raise ValueError('persona.json skills must be a list')
    if not isinstance(persona.get('begin_dialogs'), list):
        raise ValueError('persona.json begin_dialogs must be a list')


def validate_public_persona(persona_public):
    if not isinstance(persona_public, dict):
        raise ValueError('persona_public.json must be a JSON object')
    if persona_public.get('persona_id') != '微信助手':
        raise ValueError(f"Unexpected public persona_id: {persona_public.get('persona_id')!r}")
    if persona_public.get('skills') != []:
        raise ValueError('persona_public.json skills must be []')
    if persona_public.get('begin_dialogs') != []:
        raise ValueError('persona_public.json begin_dialogs must be []')
    system_prompt = persona_public.get('system_prompt')
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise ValueError('persona_public.json system_prompt must be a non-empty string')
    tools = persona_public.get('tools')
    if tools != list(PUBLIC_API_TOOLS):
        raise ValueError(
            f'persona_public.json tools must equal {list(PUBLIC_API_TOOLS)!r}, got {tools!r}'
        )


def upsert_persona(persona, *, token, base_url=None, request_fn=None):
    req_fn = request_fn or (
        lambda path, data=None, method=None, token=None: request(
            path, data=data, method=method, token=token, base_url=base_url
        )
    )
    try:
        req_fn('/personas', persona, token=token)
        return 'created'
    except urllib.error.HTTPError as error:
        error.close()
        if error.code not in [400, 409]:
            raise
        # An existing persona is updated only inside this dedicated instance.
        req_fn('/personas/by-id', persona, method='PUT', token=token)
        return 'updated'


def configure_tool_permissions(
    *,
    token,
    extra_admin_tools=(),
    public_tools=PUBLIC_API_TOOLS,
    base_url=None,
    request_fn=None,
):
    req_fn = request_fn or (
        lambda path, data=None, method=None, token=None: request(
            path, data=data, method=method, token=token, base_url=base_url
        )
    )
    public_set = set(PUBLIC_API_TOOLS)
    admin_tools = list(
        dict.fromkeys(
            [
                *DESKTOP_TOOLS,
                *ADMIN_API_TOOLS,
                *(t for t in extra_admin_tools if t not in public_set),
            ]
        )
    )
    member_tools = list(dict.fromkeys([*PUBLIC_API_TOOLS, *public_tools]))
    for tool in admin_tools:
        req_fn('/tools/' + tool + '/permission', {'permission': 'admin'}, method='PATCH', token=token)
    for tool in member_tools:
        req_fn('/tools/' + tool + '/permission', {'permission': 'member'}, method='PATCH', token=token)
    return {'admin': admin_tools, 'member': member_tools}


def _resolve_provider_id(resolved_root):
    cfg_path = resolved_root / 'data/cmd_config.json'
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            pid = cfg.get('agent_runner', {}).get('config', {}).get('model', {}).get('provider_id')
            if isinstance(pid, str) and pid.strip():
                return pid.strip()
            providers = cfg.get('provider')
            if isinstance(providers, list) and providers and isinstance(providers[0], dict):
                pid2 = providers[0].get('id')
                if isinstance(pid2, str) and pid2.strip():
                    return pid2.strip()
        except (OSError, ValueError, TypeError):
            pass
    raise ValueError('Configure a model provider in data/cmd_config.json first')


def activate(*, root=None, base_url=None, write_receipt=True, login_fn=None, request_fn=None):
    resolved_root = Path(root) if root is not None else ROOT
    persona = json.loads((resolved_root / 'persona.json').read_text(encoding='utf-8'))
    persona_public = json.loads((resolved_root / 'persona_public.json').read_text(encoding='utf-8'))
    validate_admin_persona(persona)
    validate_public_persona(persona_public)

    req_fn = request_fn or (
        lambda path, data=None, method=None, token=None: request(
            path, data=data, method=method, token=token, base_url=base_url
        )
    )
    token = login_fn() if login_fn is not None else login(root=resolved_root, base_url=base_url)

    persona_action = upsert_persona(persona, token=token, base_url=base_url, request_fn=req_fn)
    public_persona_action = upsert_persona(
        persona_public, token=token, base_url=base_url, request_fn=req_fn
    )
    req_fn(
        '/personas/by-id',
        {
            'persona_id': 'default',
            'system_prompt': '你是微信助手。默认未授权工具；没有工具时明确告知用户。',
            'tools': [],
            'skills': [],
            'begin_dialogs': [],
        },
        method='PUT',
        token=token,
    )
    permissions = configure_tool_permissions(
        token=token,
        extra_admin_tools=persona.get('tools', []),
        public_tools=persona_public['tools'],
        base_url=base_url,
        request_fn=req_fn,
    )
    provider_id = _resolve_provider_id(resolved_root)
    model = req_fn(f'/providers/{provider_id}/test', {}, token=token)
    assert model['status'] == 'available', f'Model unavailable: {model.get("error")}'

    tool_permissions = {
        **{tool: 'admin' for tool in permissions['admin']},
        **{tool: 'member' for tool in permissions['member']},
    }
    receipt = {
        'persona': persona['persona_id'],
        'persona_action': persona_action,
        'tools': persona['tools'],
        'tool_permission': 'admin',
        'public_persona': persona_public['persona_id'],
        'public_persona_action': public_persona_action,
        'public_tools': persona_public['tools'],
        'admin_tools': permissions['admin'],
        'member_tools': permissions['member'],
        'tool_permissions': tool_permissions,
        'default_persona_tools': [],
        'model': model['model'],
        'model_status': model['status'],
    }
    if write_receipt:
        evidence_dir = resolved_root / 'evidence'
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / 'activation.json').write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    return receipt


def main():
    receipt = activate()
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == '__main__':
    main()
