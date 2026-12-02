"""Read-only service, configuration, source and prior chat acceptance checks."""
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from activate import (
    ADMIN_API_TOOLS,
    BASE,
    DESKTOP_TOOLS,
    PUBLIC_API_TOOLS,
    login,
    request,
)
from prepare import snapshot

ROOT = Path(__file__).resolve().parent
SOURCE_DIRS = ('bridge_plugin', 'provider_plugin', 'api_ops_plugin')


def status(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'AstrBot-WeChat-Verification/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        return code


def has_image(value):
    if isinstance(value, dict):
        return str(value.get('type', '')).lower() == 'image' or any(has_image(x) for x in value.values())
    if isinstance(value, list):
        return any(has_image(x) for x in value)
    if isinstance(value, str):
        if value.startswith('[IMAGE]'):
            return True
        if value.startswith(('[', '{')):
            try:
                return has_image(json.loads(value))
            except ValueError:
                pass
    return False


def parse_adapter_mode(value=None):
    raw = os.getenv('WECHAT_ADAPTER_MODE') if value is None else value
    if raw is None:
        return 'platform'
    if not isinstance(raw, str):
        raise ValueError(f'WECHAT_ADAPTER_MODE must be platform or legacy, got {raw!r}')
    normalized = raw.strip().lower()
    if normalized in ('platform', 'legacy'):
        return normalized
    raise ValueError(f'WECHAT_ADAPTER_MODE must be platform or legacy, got {raw!r}')


def verify_platform_config(config, adapter_mode):
    mode = parse_adapter_mode(adapter_mode)
    platforms = config.get('platform')
    if mode == 'legacy':
        assert platforms == [], f'Unexpected IM platform configured: {platforms!r}'
        return []
    assert isinstance(platforms, list), 'cmd_config.json platform must be a list'
    assert all(
        isinstance(p, dict) and p.get('type') == 'wechat_desktop'
        for p in platforms
    ), f'Unexpected IM platform configured: {platforms!r}'
    enabled = [
        p for p in platforms
        if (p.get('type') == 'wechat_desktop' or p.get('id') == 'wechat_desktop')
        and p.get('enable') is True
    ]
    assert len(enabled) >= 1, 'Expected at least one enabled wechat_desktop platform entry in platform mode'
    return [str(p.get('id') or p.get('type')) for p in enabled]


def verify_public_persona(persona_public):
    assert isinstance(persona_public, dict), 'persona_public.json must be a JSON object'
    assert persona_public.get('persona_id') == '微信助手', f"Unexpected public persona_id: {persona_public.get('persona_id')!r}"
    assert persona_public.get('tools') == list(PUBLIC_API_TOOLS), f"Unexpected public persona tools: {persona_public.get('tools')!r}"
    assert persona_public.get('skills') == [], f"Unexpected public persona skills: {persona_public.get('skills')!r}"
    assert persona_public.get('begin_dialogs') == [], f"Unexpected public persona begin_dialogs: {persona_public.get('begin_dialogs')!r}"
    system_prompt = persona_public.get('system_prompt')
    assert isinstance(system_prompt, str) and bool(system_prompt.strip()), 'persona_public.json system_prompt must be a non-empty string'


def verify_tools(tools, persona, persona_public):
    assert isinstance(persona, dict) and persona.get('persona_id') == '微信管家', (
        f"Unexpected admin persona_id: {persona.get('persona_id') if isinstance(persona, dict) else type(persona).__name__!r}"
    )
    persona_tools = persona.get('tools')
    assert isinstance(persona_tools, list) and all(
        isinstance(t, str) and bool(t.strip()) for t in persona_tools
    ), f'persona.json tools must be a list of non-empty strings, got {persona_tools!r}'
    verify_public_persona(persona_public)
    by_name = {t['name']: t for t in tools if isinstance(t, dict) and isinstance(t.get('name'), str)}
    public_set = set(PUBLIC_API_TOOLS)
    expected_admin = list(
        dict.fromkeys(
            [
                *DESKTOP_TOOLS,
                *ADMIN_API_TOOLS,
                *(t for t in persona_tools if t not in public_set),
            ]
        )
    )
    expected_member = list(PUBLIC_API_TOOLS)

    for name in expected_admin:
        assert name in by_name, f'Missing admin tool: {name}'
        assert by_name[name].get('active') is True, f'Admin tool not active: {name}'
        assert by_name[name].get('permission') == 'admin', f'Expected admin permission for {name}, got {by_name[name].get("permission")!r}'

    for name in expected_member:
        assert name in by_name, f'Missing public tool: {name}'
        assert by_name[name].get('active') is True, f'Public tool not active: {name}'
        assert by_name[name].get('permission') == 'member', f'Expected member permission for {name}, got {by_name[name].get("permission")!r}'

    expected_known = set(expected_admin) | set(expected_member)
    unexpected_scoped = [
        name
        for name in by_name
        if name.startswith(('wechat_', 'api_ops_')) and name not in expected_known
    ]
    assert not unexpected_scoped, (
        f'Unexpected unlisted wechat_*/api_ops_* tools registered: {sorted(unexpected_scoped)!r}'
    )

    selected = [by_name[name] for name in [*expected_admin, *expected_member]]
    return selected, expected_admin, expected_member


def compute_source_hashes(root, directories=SOURCE_DIRS):
    resolved_root = Path(root)
    hashes = {}
    for directory in directories:
        target_dir = resolved_root / directory
        if not target_dir.is_dir():
            raise FileNotFoundError(f'Missing source directory: {target_dir}')
        for p in sorted(target_dir.rglob('*')):
            if not p.is_file():
                continue
            rel = p.relative_to(resolved_root)
            if any(part in ('__pycache__', '.pytest_cache') or part.startswith('.') for part in rel.parts):
                continue
            if p.suffix == '.pyc':
                continue
            hashes[rel.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def verify(
    *,
    root=None,
    base_url=None,
    adapter_mode=None,
    snapshot_fn=None,
    login_fn=None,
    request_fn=None,
    status_fn=None,
    check_output_fn=None,
    original_data_dir=None,
    http_urls=None,
    write_receipt=True,
):
    resolved_root = Path(root) if root is not None else ROOT
    resolved_mode = parse_adapter_mode(adapter_mode)
    resolved_snapshot = snapshot_fn or snapshot
    resolved_login = login_fn or (lambda: login(root=resolved_root, base_url=base_url))
    resolved_request = request_fn or (
        lambda path, data=None, method=None, token=None, timeout=120: request(
            path, data=data, method=method, token=token, timeout=timeout, base_url=base_url
        )
    )
    resolved_status = status_fn or status
    resolved_check_output = check_output_fn or subprocess.check_output

    before = json.loads((resolved_root / 'evidence/before.json').read_text(encoding='utf-8'))
    after = resolved_snapshot()
    assert before == after, 'An original container or configuration changed; inspect evidence'

    token = resolved_login()
    tools = resolved_request('/tools', token=token)
    persona = json.loads((resolved_root / 'persona.json').read_text(encoding='utf-8'))
    persona_public = json.loads((resolved_root / 'persona_public.json').read_text(encoding='utf-8'))
    selected, expected_admin, expected_member = verify_tools(tools, persona, persona_public)

    config = json.loads((resolved_root / 'data/cmd_config.json').read_text(encoding='utf-8'))
    new_platforms = verify_platform_config(config, resolved_mode)
    assert config['provider_settings']['computer_use_runtime'] == 'none'
    assert config['agent_runner']['config']['persona']['persona_id'] == '微信管家'
    assert config['admins_id'] == ['astrbot', 'wechatadmin']

    original = Path(original_data_dir or '/opt/astrbot/data').resolve()
    own = (resolved_root / 'data').resolve()
    assert own != original and original not in own.parents

    c = json.loads(resolved_check_output(['docker', 'inspect', 'astrbot-wechat'], text=True))[0]
    assert c['State']['Running'] and not c['State']['OOMKilled']
    assert c['HostConfig']['Memory'] > 0, 'A memory limit is required'
    assert set(c['NetworkSettings']['Networks']) == {os.environ.get('WECHAT_NETWORK', 'wechat-selkies_default')}
    assert all(
        str(m.get('Source', '')) != str(original)
        and '/opt/astrbot/data' not in str(m.get('Source', ''))
        and '/opt/napcat' not in str(m.get('Source', ''))
        and 'docker.sock' not in str(m.get('Source', ''))
        for m in c['Mounts']
    )

    urls = http_urls if http_urls is not None else [
        (base_url if base_url is not None else BASE).removesuffix('/api/v1') + '/',
    ]
    http = {url: resolved_status(url) for url in urls}
    expected = [200, 200, 200, 401] if http_urls is not None else [200]
    assert list(http.values()) == expected, http
    unauth_base = (base_url if base_url is not None else BASE).rstrip('/')
    unauth = resolved_status(unauth_base + '/tools')
    assert unauth == 401, unauth

    session_file = resolved_root / 'evidence/verification-session.json'
    chat_check = None
    if session_file.exists():
        sid = json.loads(session_file.read_text(encoding='utf-8'))['data']['session_id']
        history = resolved_request('/chat/sessions/' + sid, token=token)
        messages = history.get('history', [])
        chat_check = {
            'session_id': sid,
            'stored_messages': len(messages),
            'image_stored': has_image(messages),
            'running': history.get('is_running'),
        }
        assert len(messages) >= 3 and chat_check['image_stored'] and not chat_check['running'], chat_check

    log = resolved_check_output(['docker', 'logs', 'astrbot-wechat'], text=True, stderr=subprocess.STDOUT)
    plain_log = re.sub(r'\x1b\[[0-9;]*m', '', log)
    errors = [line for line in plain_log.splitlines() if '[ERROR]' in line or 'Traceback' in line or 'fatal error' in line.lower()]
    assert not errors, 'New instance has runtime errors; inspect protected service logs'

    hashes = compute_source_hashes(resolved_root)
    receipt = {
        'verification_scope': 'local configured instance',
        'adapter_mode': resolved_mode,
        'original_containers_and_configs_unchanged': True,
        'original_ids': {k: v['id'][:12] for k, v in after['containers'].items()},
        'new_container_id': c['Id'][:12],
        'image': c['Image'],
        'new_health': c['State'].get('Health', {}).get('Status'),
        'new_platforms': new_platforms,
        'public_persona': persona_public['persona_id'],
        'public_tools': expected_member,
        'admin_tools': expected_admin,
        'tools': [{'name': t['name'], 'permission': t['permission']} for t in selected],
        'http': http,
        'unauthenticated_tools_status': unauth,
        'chat_acceptance': chat_check,
        'source_sha256': hashes,
        'runtime_errors': 0,
        'real_wechat_messages_sent_in_acceptance': 0,
    }
    if write_receipt:
        evidence_dir = resolved_root / 'evidence'
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / 'verification.json').write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    return receipt


def main():
    receipt = verify()
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == '__main__':
    main()
