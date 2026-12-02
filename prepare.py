"""Initialize an independent instance from explicitly supplied private configuration."""
import argparse
import copy
import hashlib
import json
import os
import secrets
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def snapshot():
    names = os.environ.get('WECHAT_BASELINE_CONTAINERS', '').split()
    containers = json.loads(subprocess.check_output(
        ['docker', 'inspect', *names], text=True)) if names else []
    return {'containers': {c['Name'].lstrip('/'): {
        'id': c['Id'], 'started_at': c['State']['StartedAt'],
        'restart_count': c['RestartCount'], 'image': c['Image'],
    } for c in containers}, 'original_hashes': {}}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Pullable AstrBot image, preferably pinned by digest')
    parser.add_argument('--model-config', required=True, type=Path, help='Private JSON with provider_source and provider')
    parser.add_argument('--wechat-env', required=True, type=Path, help='Private CUSTOM_USER/PASSWORD file')
    args = parser.parse_args()
    os.umask(0o077)
    image = args.image
    model = json.loads(args.model_config.read_text(encoding='utf-8-sig'))
    source, selected = model['provider_source'], model['provider']
    if not source.get('id') or not selected.get('id') or selected['provider_source_id'] != source['id']:
        raise ValueError('Provider/source IDs must be present and match')
    wechat = {}
    for line in args.wechat_env.read_text(encoding='utf-8-sig').splitlines():
        if '=' in line and not line.startswith('#'):
            key, value = line.split('=', 1)
            if key in ['CUSTOM_USER', 'PASSWORD']:
                wechat[key] = value
    if set(wechat) != {'CUSTOM_USER', 'PASSWORD'} or not all(wechat.values()):
        raise ValueError('Both CUSTOM_USER and PASSWORD are required')
    assert not (ROOT / 'data/cmd_config.json').exists(), 'Already initialized; do not overwrite runtime configuration'
    for name in ['dashboard.json', 'wechat.env', 'agent-mcp-token', 'api-ops.json']:
        if (ROOT / 'secrets' / name).exists():
            raise FileExistsError('Existing credentials require review')
    subprocess.run(['docker', 'image', 'inspect', image], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['docker', 'network', 'inspect', os.environ.get('WECHAT_NETWORK', 'wechat-selkies_default')], check=True,
                   stdout=subprocess.DEVNULL)
    for folder in ['data/plugins/xiaoye_stream_only_provider', 'secrets', 'evidence']:
        (ROOT / folder).mkdir(parents=True, mode=0o700, exist_ok=True)
    (ROOT / 'evidence/before.json').write_text(json.dumps(snapshot(), indent=2), encoding='utf-8')

    default_code = 'import json; from astrbot.core.config.default import DEFAULT_CONFIG; print(json.dumps(DEFAULT_CONFIG))'
    result = subprocess.check_output(
        ['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', image,
         '-c', default_code], text=True)
    defaults = json.loads(result.strip().splitlines()[-1])
    defaults['provider_sources'] = [copy.deepcopy(source)]
    defaults['provider'] = [copy.deepcopy(selected)]
    defaults['provider'][0]['modalities'] = ['text', 'image', 'tool_use']
    defaults['platform'] = []
    defaults['persona'] = []
    defaults['timezone'] = 'Asia/Singapore'
    defaults['provider_settings'].update({
        'computer_use_runtime': 'none', 'persona_pool': ['微信管家'],
        'provider_pool': [selected['id']], 'streaming_response': True,
        'show_tool_use_status': True, 'show_tool_call_result': False,
        'reachability_check': False,
    })
    defaults['provider_settings']['proactive_capability']['add_cron_tools'] = False
    runner = defaults['agent_runner']['config']
    runner['model'].update({'provider_id': selected['id'], 'request_max_retries': 1})
    runner['persona']['persona_id'] = '微信管家'
    runner['misc'].update({'max_steps': 24, 'tool_call_timeout': 75})
    defaults['plugin_set'] = ['*']
    defaults['disable_metrics'] = True
    defaults['admins_id'] = ['astrbot', 'wechatadmin']
    defaults['platform_settings']['ignore_bot_self_message'] = True
    password = secrets.token_urlsafe(24)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 600000).hex()
    defaults['dashboard'].update({
        'username': 'wechatadmin', 'password': hashlib.md5(password.encode()).hexdigest(),
        'pbkdf2_password': f'pbkdf2_sha256$600000${salt.hex()}${digest}',
        'password_storage_upgraded': True,
        'password_change_required': False, 'jwt_secret': secrets.token_urlsafe(48),
        'host': '0.0.0.0', 'port': 6185, 'trust_proxy_headers': False,
    })
    (ROOT / 'data/cmd_config.json').write_text(json.dumps(defaults, ensure_ascii=False, indent=2), encoding='utf-8')
    (ROOT / 'data/mcp_server.json').write_text('{"mcpServers": {}}\n', encoding='utf-8')
    (ROOT / 'secrets/dashboard.json').write_text(json.dumps({
        'url': os.environ.get('ASTRBOT_PUBLIC_URL', 'http://127.0.0.1:6186/'), 'username': 'wechatadmin',
        'password': password,
    }), encoding='utf-8')
    (ROOT / 'secrets/wechat.env').write_text(''.join(f'{k}={v}\n' for k, v in wechat.items()), encoding='utf-8')
    manifest = {'version': '4.29.1', 'image': image, 'model': selected['id'],
                'source_type': source['type'], 'port': '127.0.0.1:6186',
                'original_config_copied': False, 'explicit_model_configuration': True}
    (ROOT / 'evidence/initialization.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    (ROOT / 'secrets/agent-mcp-token').write_text(secrets.token_urlsafe(48) + '\n', encoding='utf-8')
    api_example = ROOT / 'examples/api-ops.example.json'
    (ROOT / 'secrets/api-ops.json').write_text(api_example.read_text(encoding='utf-8'), encoding='utf-8')
    print(json.dumps(manifest))


if __name__ == '__main__':
    main()
