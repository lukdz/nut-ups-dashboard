#!/usr/bin/python3
"""Reads UPS values from NUT.

collect  store them in VictoriaMetrics every 15 seconds
log      keep a plain text copy with upslog
check    report the state to Uptime Kuma once
verify   used by the installer: wait until new readings arrive everywhere
"""
import base64, json, os, shlex, socket, sys, time, tomllib, urllib.parse, urllib.request
from pathlib import Path



def load(path):
    """Read the settings and stop with a clear message if one is wrong."""
    try:
        config = tomllib.loads(Path(path).read_text())
    except (OSError, ValueError) as error:
        raise SystemExit(f'Cannot read {path}: {error}')
    text = lambda value: isinstance(value, str) and value.strip()
    whole = lambda value: isinstance(value, int) and not isinstance(value, bool) and value >= 0
    rules = {
        'ups': (text, 'must be a name in quotes'), 'nut_host': (text, 'must be text'), 'nut_port': (whole, 'must be a number'),
        'listen': (text, 'must be an address in quotes'), 'port': (whole, 'must be a number'), 'timezone': (text, 'must be text'),
        'server_name': (text, 'must be text'), 'shutdown_delay': (whole, 'must be a number of seconds'), 'kuma': (text, 'must be an address in quotes'),
        'database': (text, 'must be text'), 'events_log': (text, 'must be text'), 'readings_log': (text, 'must be text'),
        'mains_volts': (lambda value: isinstance(value, list) and len(value) == 3 and all(map(whole, value)) and 0 < value[0] < value[1] < value[2], 'must be three rising numbers'),
        'machines': (lambda value: isinstance(value, dict) and all(name.strip() and isinstance(at, list) and at and all(map(text, at)) for name, at in value.items()),
                     'needs lines like "File server" = ["192.0.2.10"]'),
        'others': (lambda value: isinstance(value, dict) and all(name.strip() and text(note) for name, note in value.items()), 'needs lines like "Router" = "Runs until empty"'),
    }
    for name, value in config.items():
        if name not in rules:
            raise SystemExit(f'{path}: unknown setting {name}')
        if not rules[name][0](value):
            raise SystemExit(f'{path}: {name} {rules[name][1]}')
    if 'ups' not in config:
        raise SystemExit(f'{path}: ups is missing')
    return config


CONFIG = load(os.environ.get('UPS_CONFIG', '/etc/ups-history/config.toml'))
UPS = CONFIG['ups']
NUT = (CONFIG.get('nut_host', '127.0.0.1'), CONFIG.get('nut_port', 3493))
VM = CONFIG.get('database', 'http://127.0.0.1:8428')
RAW_LOG = Path(CONFIG.get('readings_log', '/var/log/ups/readings.log'))
INTERVAL = 15
VALUES = {
    'input.voltage': 'ups_input_voltage_volts',
    'battery.voltage': 'ups_battery_voltage_volts',
    'battery.charge': 'ups_battery_charge_percent',
    'battery.runtime': 'ups_battery_runtime_seconds',
    'ups.load': 'ups_load_percent',
}
FLAGS = {'OB': 'ups_on_battery', 'LB': 'ups_low_battery', 'RB': 'ups_replace_battery'}
PROBLEMS = {'OB': 'On battery', 'LB': 'Low battery', 'RB': 'Replace battery', 'OVER': 'Overloaded',
            'OFF': 'UPS output off', 'FSD': 'Forced shutdown'}


def secret(name):
    return (Path(os.environ['CREDENTIALS_DIRECTORY']) / name).read_text().strip()


def read_ups():
    """Return current variables. Stale data or a missing driver raises instead of returning old values."""
    values = {}
    with socket.create_connection(NUT, timeout=5) as connection:
        connection.settimeout(5)
        connection.sendall(f'LIST VAR {UPS}\n'.encode())
        for line in connection.makefile(encoding='utf-8', errors='replace'):
            if line.startswith('ERR'):
                raise RuntimeError(line.strip())
            if line.startswith('END'):
                if 'ups.status' not in values:
                    raise RuntimeError('ups.status missing')
                return values
            if line.startswith('VAR'):
                _, _, name, value = shlex.split(line)
                values[name] = value
    raise RuntimeError('Connection closed early')


def vm_request(path, data=None):
    request = urllib.request.Request(VM + path, data=data)
    login = base64.b64encode(f"ups:{secret('password')}".encode()).decode()
    request.add_header('Authorization', 'Basic ' + login)
    with urllib.request.urlopen(request, timeout=8) as response:
        return response.read()


def metrics():
    try:
        values = read_ups()
    except Exception:
        return 'ups_connected 0\n'
    lines = ['ups_connected 1']
    for name, metric in VALUES.items():
        try:
            lines.append(f'{metric} {float(values[name])}')
        except (KeyError, ValueError):
            pass
    status = values['ups.status'].split()
    lines += [f'{metric} {int(flag in status)}' for flag, metric in FLAGS.items()]
    return '\n'.join(lines) + '\n'


def collect():
    failing = False
    while True:
        try:
            vm_request('/api/v1/import/prometheus', metrics().encode())
            if failing:
                print('Storage recovered', flush=True)
            failing = False
        except Exception as error:
            if not failing:
                print('Storage failed:', error, flush=True)
            failing = True
        time.sleep(INTERVAL - time.time() % INTERVAL)


def log():
    """Tab-separated: time, status, input V, battery %, battery V, runtime s, load %. NA means no UPS contact."""
    names = 'ups.status', 'input.voltage', 'battery.charge', 'battery.voltage', 'battery.runtime', 'ups.load'
    line = '\t'.join(['%TIME @Y-@m-@dT@H:@M:@S@z%', *(f'%VAR {name}%' for name in names)])
    os.execv('/usr/bin/upslog', ['upslog', '-F', '-s', f'{UPS}@{NUT[0]}:{NUT[1]}', '-l', str(RAW_LOG), '-i', str(INTERVAL), '-f', line])


def check_history():
    try:
        query = urllib.parse.urlencode({'query': 'time() - timestamp(ups_connected[5m])'})
        result = json.loads(vm_request('/api/v1/query?' + query))['data']['result']
        age = float(result[0]['value'][1]) if result else None
    except Exception:
        return False, 'History database is not answering'
    if age is None or age > 120:
        return False, 'No new readings in the history database'
    try:
        raw_age = time.time() - RAW_LOG.stat().st_mtime
    except OSError:
        return False, 'Raw log is missing'
    if raw_age > 120:
        return False, f'Raw log stopped {raw_age / 60:.0f} min ago'
    return True, 'Recording'


def verify():
    """Old readings must not hide a service that is broken now, so only new ones count."""
    began, missing = time.time(), ''
    listen = CONFIG.get('listen', '0.0.0.0')
    page = f"http://{'127.0.0.1' if listen == '0.0.0.0' else listen}:{CONFIG.get('port', 9000)}/api/status"
    while time.time() < began + 90:
        time.sleep(2)
        try:
            missing = 'ups-page does not answer'
            with urllib.request.urlopen(page, timeout=5) as response:
                if json.load(response)['state'] == 'lost':
                    continue
            missing = 'ups-readings writes no readings'
            if RAW_LOG.stat().st_mtime < began:
                continue
            missing = 'ups-collector stores no readings in ups-database'
            query = urllib.parse.urlencode({'query': 'timestamp(ups_connected[1m]) and ups_connected > 0'})
            result = json.loads(vm_request('/api/v1/query?' + query))['data']['result']
            if result and float(result[0]['value'][1]) >= began:
                return 0
        except (OSError, ValueError):
            pass
    print(missing, file=sys.stderr)
    return 1


def results():
    try:
        values = read_ups()
    except Exception as error:
        yield 'UPS connection', False, f'No contact with the UPS ({error})'
        yield 'UPS mains power', False, 'Unknown, no contact with the UPS'
    else:
        yield 'UPS connection', True, values.get('ups.model', 'UPS') + ' answering'
        status = values['ups.status'].split()
        problems = [text for flag, text in PROBLEMS.items() if flag in status]
        if 'OL' not in status and not problems:
            problems = ['Unexpected status ' + values['ups.status']]
        try:
            runtime = f"{float(values['battery.runtime']) / 60:.0f} min"
        except (KeyError, ValueError):
            runtime = 'unknown runtime'
        detail = (f"{values.get('battery.charge', '?')}% battery, {runtime}, "
                  f"{values.get('ups.load', '?')}% load, {values.get('input.voltage', '?')} V input")
        yield 'UPS mains power', not problems, ', '.join(problems or ['On mains']) + '. ' + detail
    yield 'UPS history', *check_history()


def check():
    tokens, address = json.loads(secret('kuma')), CONFIG['kuma'].rstrip('/') + '/'
    failed = False
    for name, ok, message in results():
        print(name, 'up' if ok else 'down', message, flush=True)
        query = urllib.parse.urlencode({'status': 'up' if ok else 'down', 'msg': message})
        try:
            with urllib.request.urlopen(address + tokens[name] + '?' + query, timeout=6) as response:
                if not json.load(response)['ok']:
                    raise RuntimeError('rejected')
        except Exception as error:
            print(name, 'delivery failed:', type(error).__name__, flush=True)
            failed = True
    return int(failed)


if __name__ == '__main__':
    raise SystemExit({'collect': collect, 'log': log, 'check': check, 'verify': verify}[sys.argv[1]]())
