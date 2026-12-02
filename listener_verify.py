"""Read listener status without changing state or sending messages."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    directory = ROOT / 'data/plugin_data/wechat_desktop'
    config = json.loads((directory / 'listener.json').read_text(encoding='utf-8'))
    state = json.loads((directory / 'state.json').read_text(encoding='utf-8'))
    status = json.loads((directory / 'status.json').read_text(encoding='utf-8'))
    print(json.dumps({
        'enabled': config['enabled'],
        'interval_seconds': config['interval_seconds'],
        'pending_send': bool(state['pending']),
        'reply_count': status.get('reply_count', 0),
        'scope': 'local state only; login and delivery are not verified',
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()
