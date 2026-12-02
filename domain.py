"""Optional first-time Cloudflare DNS and nginx setup with explicit configuration."""
import argparse
import ipaddress
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['preflight', 'certificate', 'publish'])
    parser.add_argument('--domain', required=True)
    parser.add_argument('--zone', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--acme', default='/usr/bin/acme.sh')
    parser.add_argument('--acme-home', default='/root/.acme.sh')
    args = parser.parse_args()
    domain = args.domain.lower()
    zone_name = args.zone.lower()
    for value in (domain, zone_name):
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', value):
            parser.error('Use an ASCII DNS name')
    if not domain.endswith('.' + zone_name):
        parser.error('Domain must belong to the supplied zone')
    origin = str(ipaddress.IPv4Address(args.origin))
    token = os.environ['CLOUDFLARE_API_TOKEN']
    os.umask(0o077)

    def api(path, data=None):
        req = urllib.request.Request(
            'https://api.cloudflare.com/client/v4/' + path,
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
            data=json.dumps(data).encode() if data is not None else None)
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.load(response)
        if not result['success']:
            raise RuntimeError('Cloudflare rejected the request; inspect account permissions')
        return result['result']

    zones = api('zones?' + urllib.parse.urlencode({'name': zone_name, 'status': 'active'}))
    if len(zones) != 1:
        raise ValueError('Expected exactly one accessible active zone')
    records_path = f"zones/{zones[0]['id']}/dns_records"
    query = '?' + urllib.parse.urlencode({'name': domain})
    records = api(records_path + query)
    if records and (len(records) != 1 or any(
            r['type'] != 'A' or r['content'] != origin or not r['proxied'] for r in records)):
        raise ValueError('Existing DNS records conflict; review before continuing')
    cert_dir = Path('/etc/nginx/certs') / domain
    if args.action == 'certificate':
        cert_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        environment = os.environ.copy()
        environment['CF_Token'] = token
        subprocess.run([args.acme, '--issue', '--home', args.acme_home,
                        '--dns', 'dns_cf', '-d', domain, '--server', 'letsencrypt',
                        '--keylength', 'ec-256', '--dnssleep', '20'], env=environment, check=True)
        subprocess.run([args.acme, '--install-cert', '--home', args.acme_home,
                        '-d', domain, '--ecc', '--key-file', str(cert_dir / 'key.pem'),
                        '--fullchain-file', str(cert_dir / 'fullchain.pem'),
                        '--reloadcmd', 'nginx -t && systemctl reload nginx'], check=True)
    elif args.action == 'publish':
        available = Path('/etc/nginx/sites-available') / domain
        enabled = Path('/etc/nginx/sites-enabled') / domain
        if available.exists() or enabled.is_symlink() or enabled.exists():
            raise FileExistsError('Existing nginx site requires manual review')
        template = (ROOT / 'nginx.conf').read_text(encoding='utf-8')
        available.write_text(template.replace('bot.example.com', domain), encoding='utf-8')
        enabled.symlink_to(available)
        try:
            subprocess.run(['nginx', '-t'], check=True)
        except subprocess.CalledProcessError:
            enabled.unlink()
            available.unlink()
            raise
        subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
        if not records:
            api(records_path, {'type': 'A', 'name': domain, 'content': origin,
                               'ttl': 1, 'proxied': True, 'comment': 'AstrBot WeChat'})
    print(json.dumps({'domain': domain, 'action': args.action, 'records': len(records)}))


if __name__ == '__main__':
    main()
