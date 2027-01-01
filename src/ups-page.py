#!/usr/bin/python3
"""UPS status page. Reads NUT, the event log and VictoriaMetrics. Never writes or sends commands."""
import collections, datetime, importlib.util, json, math, os, socket, socketserver, sys, threading, time, urllib.error, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Project browsers look in the repository root. The installer uses a dashboard-specific name.
FAVICON = HERE.parent / 'favicon.svg' if HERE.name == 'src' else HERE / 'ups-page.svg'
spec = importlib.util.spec_from_file_location('ups_history', HERE / 'ups-history.py')
ups = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ups)

CONFIG = ups.CONFIG
EVENTS = Path(CONFIG.get('events_log', '/var/log/ups/events.log'))
POLL = 2
CONTACT_GRACE = 10
# Seconds on battery before the machines shut down. Without it they wait for a low battery, as NUT does by default.
SHUTDOWN_DELAY = CONFIG.get('shutdown_delay')
STUCK_AFTER = 180
LOW_CHARGE = 20
SETTLE = 600  # A shutdown that has started continues after mains returns.
RANGES = {'1h': 3600, '24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400, '1y': 365 * 86400}
# Seconds between chart points. The shortest one that keeps a chart under POINTS is used.
STEPS, POINTS = (30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 28800, 86400), 400
# Machines with automatic shutdown and the addresses they connect from.
MACHINES = {name: set(addresses) for name, addresses in CONFIG.get('machines', {}).items()}


def page():
    """The page with its settings filled in. A '<' could end the script early, so it is escaped."""
    settings = {'zone': CONFIG.get('timezone'), 'server': CONFIG.get('server_name', 'the UPS server'),
                'mains': CONFIG.get('mains_volts', [207, 230, 253]), 'others': list(CONFIG.get('others', {}).items())}
    return (HERE / 'ups-page.html').read_text().replace('/*SETTINGS*/null', json.dumps(settings).replace('<', '\\u003c')).encode()


PAGE = page()


def number(values, name):
    try:
        value = float(values[name])
    except (KeyError, ValueError):
        return None
    return value if math.isfinite(value) else None


def read_clients():
    found = set()
    with socket.create_connection(ups.NUT, timeout=5) as connection:
        connection.settimeout(5)
        connection.sendall(f'LIST CLIENT {ups.UPS}\n'.encode())
        for line in connection.makefile(encoding='utf-8', errors='replace'):
            if line.startswith('ERR'):
                raise RuntimeError(line.strip())
            if line.startswith('END'):
                return {name for name, addresses in MACHINES.items() if addresses & found}
            if line.startswith('CLIENT'):
                found.add(line.split()[2])
    raise RuntimeError('Connection closed early')


def read_events():
    """Keep NUT timestamps, even when a whole cut falls between two readings."""
    events, pending = [], {}
    recovery = {'ONLINE': 'ONBATT', 'COMMOK': 'COMMBAD'}
    for line in EVENTS.read_text(errors='replace').splitlines():
        try:
            stamp, event = line.split()[:2]
            at = datetime.datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            continue
        if event in recovery:
            previous = pending.pop(recovery[event], None)
            if previous:
                previous['end'] = max(at, previous['start'])
        elif event in ('ONBATT', 'COMMBAD', 'LOWBATT', 'REPLBATT', 'FSD'):
            entry = {'type': event, 'start': at, 'end': None}
            events.append(entry)
            if event in recovery.values():
                pending[event] = entry
    return events


def read_cuts():
    return [[e['start'], e['end']] for e in read_events() if e['type'] == 'ONBATT']


class Monitor:
    """Polls NUT in the background, so a power cut needs no database and no page view.

    Durations use the monotonic clock because a Raspberry Pi has no battery-backed clock.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.values, self.good, self.good_wall = {}, None, None
        self.clients, self.clients_good = set(), None
        self.since = self.since_wall = self.critical = None
        self.start_known = False
        self.ready = set()
        self.ended = self.ended_wall = self.ended_start = self.length = None
        self.settling = set()
        self.trace = collections.deque(maxlen=1800)

    def poll(self, now=None):
        try:
            values = ups.read_ups()
        except Exception:
            return
        now = time.monotonic() if now is None else now
        try:
            clients, clients_good = read_clients(), now
        except Exception:
            clients, clients_good = self.clients, self.clients_good
        with self.lock:
            first = self.good is None
            self.values, self.good, self.good_wall = values, now, time.time()
            self.clients, self.clients_good = clients, clients_good
            if 'OB' in values['ups.status'].split():
                if self.since is None:
                    self.start_cut(now, first)
                if self.critical is None and {'LB', 'FSD'} & set(values['ups.status'].split()):
                    self.critical = now
                self.trace.append((round(self.good_wall), number(values, 'battery.charge')))
                # Machines disconnect as they shut down, so remember who was connected.
                self.ready |= clients
            else:
                if self.since is not None:
                    self.end_cut(now)
                self.ready = set(clients)
                self.settling &= clients
                if self.ended is not None and now - self.ended > SETTLE:
                    self.settling = set()

    def start_cut(self, now, first):
        self.since, self.since_wall, self.start_known = now, self.good_wall, not first
        self.ended, self.settling, self.critical = None, set(), None
        self.trace.clear()
        if not first:
            return
        # The page started during a cut. The log knows the start, unless it is from before the last boot.
        try:
            start, end = read_cuts()[-1]
        except (OSError, IndexError):
            return
        booted = time.time() - time.monotonic() - 60
        if end is None and booted < start < self.good_wall:
            self.since, self.since_wall, self.start_known = now - (self.good_wall - start), start, True

    def end_cut(self, now):
        self.length = now - self.since
        self.ended, self.ended_wall, self.ended_start = now, self.good_wall, self.since_wall
        # Polling can see the cut later than the machines do.
        overdue = self.overdue(now)
        self.settling = set(self.ready) if overdue is not None and overdue + POLL >= 0 else set()
        self.since = self.since_wall = None

    def overdue(self, now):
        """Seconds since the machines should have started to shut down. None if they wait for a low battery."""
        if self.critical is not None and (SHUTDOWN_DELAY is None or self.critical - self.since < SHUTDOWN_DELAY):
            return now - self.critical
        return None if SHUTDOWN_DELAY is None else now - self.since - SHUTDOWN_DELAY

    def run(self):
        while True:
            self.poll()
            time.sleep(POLL)

    def machine(self, name, now, elapsed, low):
        known = self.clients_good is not None and now - self.clients_good <= CONTACT_GRACE
        here = name in self.clients
        if elapsed is None:
            if not known:
                return 'unknown'
            return 'settling' if here and 'FSD' in self.values['ups.status'].split() or name in self.settling else 'ready' if here else 'absent'
        if name not in self.ready:
            # Never suggest acting on it. Someone in a hurry could switch on a computer that was off.
            return 'unknown' if self.clients_good is None else 'absent'
        if not here:
            return 'gone'
        overdue = self.overdue(now)
        if overdue is None or overdue < 0:
            return 'waiting'
        return 'stuck' if known and (overdue > STUCK_AFTER or overdue > 60 and low) else 'stopping'

    def status(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            values = self.values
            age = None if self.good is None else max(0, now - self.good)
            flags = values.get('ups.status', '').split()
            if age is None or age > CONTACT_GRACE:
                state = 'lost'
            elif 'OB' in flags:
                state = 'battery'
            elif 'OL' in flags and not {'OFF', 'FSD'} & set(flags):
                state = 'mains'
            else:
                state = 'problem'
            elapsed = None if self.since is None else max(0, now - self.since)
            recent = self.ended is not None and now - self.ended <= SETTLE
            charge = number(values, 'battery.charge')
            low = bool({'LB', 'FSD'} & set(flags)) or charge is not None and charge <= LOW_CHARGE
            trace = list(self.trace)
            step = max(1, len(trace) // 200)
            return {
                'state': state, 'age': age, 'elapsed': elapsed, 'start_known': self.start_known, 'flags': flags, 'last_good': self.good_wall,
                'restored_after': self.length if recent else None,
                'low': low, 'timed': SHUTDOWN_DELAY is not None, 'charge': charge, 'runtime': number(values, 'battery.runtime'),
                'load': number(values, 'ups.load'), 'mains': number(values, 'input.voltage'),
                'battery': number(values, 'battery.voltage'),
                'model': ' '.join(filter(None, (values.get('ups.mfr'), values.get('ups.model')))),
                'machines': [[name, self.machine(name, now, elapsed, low)] for name in MACHINES],
                'trace': trace[::-step][::-1] if self.since is not None else [],
            }

    def events(self, first, now):
        """Keep the live cut visible while the event log catches up."""
        events = read_events()
        last = next((e for e in reversed(events) if e['type'] == 'ONBATT'), None)
        with self.lock:
            opened = last and last['end'] is None
            # ONLINE may reach the log before the next live poll.
            if self.since is not None and (not last or opened or last['end'] < int(self.good_wall)):
                if not opened or last['start'] <= self.since_wall - 60:
                    last = {'type': 'ONBATT', 'start': int(self.since_wall), 'end': None}
                    events.append(last)
                # Keep the start for recovery advice even if the UPS has gone silent.
                if time.monotonic() - self.good <= CONTACT_GRACE:
                    last['state'] = 'now'
            elif (opened and self.ended is not None and time.monotonic() - self.ended < 60
                  and self.ended_start - 60 < last['start'] <= self.ended_wall):
                last['end'] = self.ended_wall
                last['estimated_end'] = True

        result = []
        for event in events:
            if event['type'] == 'ONBATT':
                event.setdefault('state', 'ended' if event['end'] is not None else 'unknown')
            if event.get('state') == 'now' or (event['start'] <= now and (event['end'] or event['start']) >= first):
                result.append(event)
        return result


def query(expression, start, end, step):
    """Return {rollup label: [[time, value], ...]}. Plain queries have one entry named None."""
    data = urllib.parse.urlencode({'query': expression, 'start': start, 'end': end, 'step': step})
    result = json.loads(ups.vm_request('/api/v1/query_range?' + data))['data']['result']
    return {series['metric'].get('rollup'): [[int(at), float(value)] for at, value in series['values'] if math.isfinite(float(value))]
            for series in result}


def window():
    """Start of the 30 calendar days returned by /api/cuts."""
    return datetime.datetime.combine(datetime.date.today() - datetime.timedelta(29), datetime.time()).timestamp()


class Database:
    """Reads the database in one background thread. Requests get what is cached and never wait."""

    def __init__(self):
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.wanted, self.cache, self.first = set(), {}, None

    def get(self, name, max_age):
        """Return (data, age) and ask for a refresh if it is older than max_age(data) seconds."""
        with self.lock:
            data, at = self.cache.get(name, (None, None))
            age = None if at is None else time.monotonic() - at
            if name not in self.wanted and (age is None or age > max_age(data)):
                self.wanted.add(name)
                self.wake.set()
        return data, age

    def read(self, name):
        now = int(time.time())
        if name in RANGES:
            start = self.start(now - RANGES[name])
            step = next((step for step in STEPS if (now - start) / step <= POINTS), STEPS[-1])
            charts = {key: query(f'rollup({metric})', start, now, step) for key, metric in (
                ('mains', 'ups_input_voltage_volts'), ('charge', 'ups_battery_charge_percent'),
                ('battery', 'ups_battery_voltage_volts'), ('load', 'ups_load_percent'),
                ('runtime', 'ups_battery_runtime_seconds'))}
            since = start if start > now - RANGES[name] else None
            return {'step': step, 'since': since, 'start': start, 'end': now, 'charts': charts}
        if name == 'cuts':
            first = int(window())
            return {datetime.date.fromtimestamp(at).isoformat()
                    for at, _ in query('max_over_time(ups_connected[15m]) == 1', first + 900, now, 900).get(None, [])}

        # Cache by cut, independently of chart resolution and the selected range.
        start, end = name
        # The UPS can report its lowest charge shortly after mains returns.
        points = query('ups_battery_charge_percent', start, end + 60, max(15, (end - start) // 1000)).get(None, [])
        before = query('ups_battery_charge_percent', start, start, 15).get(None, [])
        # Recent readings can change. Older gaps can fill in after a database outage.
        ttl = 15 if now < end + 90 else 86400 if before and points else 300
        return {'from': before[0][1] if before else None, 'low': min((v for _, v in points), default=None), 'ttl': ttl}

    def add_charge(self, cut):
        """Return True while the first charge lookup is pending."""
        values = None
        # Wait for ONLINE so a poll's approximate end cannot briefly show a
        # different result or cause a second lookup when the log catches up.
        if cut['end'] is not None and not cut.get('estimated_end'):
            values, _ = self.get((int(cut['start']), int(cut['end'])), lambda data: data['ttl'])
        cut['from'] = values and values['from']
        cut['low'] = values and values['low']
        return cut['end'] is not None and values is None

    def start(self, wanted):
        """Start of a chart. Without older readings a longer range must not look coarser than a shorter one."""
        if self.first is None:
            data = urllib.parse.urlencode({'query': 'tfirst_over_time(ups_connected[400d])'})
            result = json.loads(ups.vm_request('/api/v1/query?' + data))['data']['result']
            first = int(float(result[0]['value'][1])) if result else None
            # A clock that was wrong at boot can leave a time in the future. Do not keep it.
            self.first = first if first and first <= time.time() else None
        return max(wanted, self.first or wanted)

    def refresh(self):
        """Refresh a batch. Leave each key pending during I/O so retries share the read."""
        good = True
        for _ in range(16):
            with self.lock:
                if not self.wanted:
                    return good
                # A newly selected range takes priority over remaining charge lookups.
                name = next((k for k in (*RANGES, 'cuts') if k in self.wanted), None)
                if name is None:
                    name = next(iter(self.wanted))
            try:
                data = self.read(name)
            except Exception as error:
                print('Reading', name, 'failed:', type(error).__name__, error, flush=True)
                good = False
                with self.lock:
                    self.wanted.remove(name)
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                    if error.code < 500:
                        continue
                # Back off after one timeout instead of waiting once per cut.
                if isinstance(error, OSError):
                    break
            else:
                with self.lock:
                    self.cache[name] = data, time.monotonic()
                    self.wanted.remove(name)
        with self.lock:
            if self.wanted:
                self.wake.set()
        return good

    def run(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            if not self.refresh():
                time.sleep(10)


def cut_history():
    data, age = database.get('cuts', lambda data: 60)
    result = {'age': age, 'cuts': None, 'days': None, 'recording': True, 'charge_pending': False}
    try:
        cuts = [e for e in monitor.events(window(), time.time()) if e['type'] == 'ONBATT']
    except FileNotFoundError:
        return {**result, 'recording': False}
    except OSError as error:
        print('Reading the event log failed:', error, flush=True)
        return result
    cut_days = set()
    for cut in cuts:
        at = datetime.date.fromtimestamp(cut['start'])
        last = datetime.date.fromtimestamp(cut['end'] or (time.time() if cut['state'] == 'now' else cut['start']))
        while at <= last:
            cut_days.add(at.isoformat())
            at += datetime.timedelta(1)
    result['days'] = []
    for back in range(29, -1, -1):
        day = (datetime.date.today() - datetime.timedelta(back)).isoformat()
        kind = 'cut' if day in cut_days else 'ok' if data and day in data else 'none'
        result['days'].append([day, kind])
    result['count'] = len(cuts)
    result['cuts'] = cuts[:-9:-1]
    for cut in result['cuts']:
        del cut['type']
        if database.add_charge(cut):
            result['charge_pending'] = True
    return result


def chart_history(name):
    # A new installation has no readings yet. Look again soon.
    data, age = database.get(name, lambda data: min(900, max(60, data['step'])) if any(data['charts'].values()) else 3)
    # Read the log even if the charts are cached, loading or unavailable.
    now = time.time()
    first = int(now) - RANGES[name]
    result = {'age': age, 'events': None, 'recording': True, 'charge_pending': False}
    result.update(data or dict(step=None, since=None, start=None, end=None, charts=None))
    if data:
        # Move the plot and log together, even when only cached readings are available.
        since = data['since']
        if since is None or not first < since <= now:
            since = None
        result.update(start=since or first, end=int(now), since=since)
        result['charts'] = {
            key: {label: [p for p in points if result['start'] <= p[0] <= result['end']]
                  for label, points in series.items()}
            for key, series in data['charts'].items()}
    try:
        result['events'] = monitor.events(first, now)
    except FileNotFoundError:
        result['recording'] = False
    except OSError as error:
        print('Reading the event log failed:', error, flush=True)
    for event in result['events'] or []:
        if event['type'] == 'ONBATT' and database.add_charge(event):
            result['charge_pending'] = True
    return result


monitor, database = Monitor(), Database()


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version, sys_version = 'ups-page', ''

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/':
            self.reply(200, PAGE, 'text/html; charset=utf-8')
        elif path == '/favicon.svg' and FAVICON.is_file():
            self.reply(200, FAVICON.read_bytes(), 'image/svg+xml')
        elif path == '/api/status':
            self.reply(200, json.dumps(monitor.status()).encode())
        elif path == '/api/cuts':
            self.reply(200, json.dumps(cut_history()).encode())
        elif path.startswith('/api/charts/') and path[12:] in RANGES:
            self.reply(200, json.dumps(chart_history(path[12:])).encode())
        else:
            self.reply(404, b'{}')

    def reply(self, code, body, kind='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    """Limits open connections, so one slow or broken device cannot block the page for others."""
    daemon_threads = True
    TOTAL, PER_ADDRESS = 28, 8

    def __init__(self, *args):
        self.open, self.open_lock = collections.Counter(), threading.Lock()
        super().__init__(*args)

    def server_bind(self):
        # The standard version looks up the host name, which can hang while DNS is down.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def verify_request(self, request, client_address):
        with self.open_lock:
            if self.open.total() >= self.TOTAL or self.open[client_address[0]] >= self.PER_ADDRESS:
                return False
            self.open[client_address[0]] += 1
            return True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.open_lock:
                self.open[client_address[0]] -= 1
                self.open += collections.Counter()

    def handle_error(self, request, client_address):
        # Closed and timed-out connections are normal. Real faults belong in the journal.
        if not isinstance(sys.exception(), OSError):
            super().handle_error(request, client_address)


def serve(address, port):
    for worker in (monitor.run, database.run):
        threading.Thread(target=worker, daemon=True).start()
    Server((address, port), Handler).serve_forever()


if __name__ == '__main__':
    serve(CONFIG.get('listen', '0.0.0.0'), CONFIG.get('port', 9000))
