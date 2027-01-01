#!/usr/bin/env python3
"""Tests and demo with a simulated UPS and database on localhost. Needs only Python 3.11 or newer.

test-ups-page.py               run the tests
test-ups-page.py demo STATE    serve the page on http://127.0.0.1:9900/
In demo battery, the charge falls to 0% in about 95 seconds and then the server dies.
Set PAGE_PORT for another port.
States: mains, charging, battery, low, stuck, restored, lost, lostcut, off, forced, replace
"""
import datetime, http.server, importlib.util, json, math, os, socketserver, socket, sys, tempfile, threading, time, unittest, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
FILES, MEDIA, MAC = '192.0.2.10', '192.0.2.11', '192.0.2.21'


class FakeUps(socketserver.StreamRequestHandler):
    status, charge, runtime, volts, clients, alive = 'OL', 100, 607, 236, [FILES, MEDIA, MAC], True

    def handle(self):
        fake = FakeUps
        command = self.rfile.readline().decode().strip()
        if command == 'LIST VAR office':
            if not fake.alive:
                return self.wfile.write(b'ERR DATA-STALE\n')
            values = {'ups.status': fake.status, 'ups.mfr': 'Example', 'ups.model': 'Simulated UPS', 'battery.charge': fake.charge, 'battery.runtime': fake.runtime,
                      'ups.load': 56, 'input.voltage': fake.volts, 'battery.voltage': 11.1 if 'OB' in fake.status else 13.7}
            lines = [f'VAR office {name} "{value}"' for name, value in values.items()] + ['END LIST VAR office']
        elif command == 'LIST CLIENT office':
            lines = [f'CLIENT office {address}' for address in fake.clients] + ['END LIST CLIENT office']
        else:
            raise AssertionError('Unexpected NUT command ' + command)
        self.wfile.write(('BEGIN\n' + '\n'.join(lines) + '\n').encode())


class FakeDatabase(http.server.BaseHTTPRequestHandler):
    broken, days, before = False, 4, 100

    def do_GET(self):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(self.path.split('?')[1]).items()}
        first = time.time() - self.days * 86400
        if 'tfirst' in q['query']:
            return self.answer([{'metric': {}, 'value': [time.time(), str(first)]}] if self.days else [])
        start, end, step, text = int(q['start']), int(q['end']), int(q['step']), q['query']
        points = []
        for at in range(start, end + 1, step):
            if at < first or time.time() - 9 * 3600 < at < time.time() - 7 * 3600:
                continue
            points.append(at)
        wave = lambda at: 238 + 5 * math.sin(at / 14000)
        cut = lambda at: 0 <= time.time() - 40000 - at < step
        if 'rollup' in text:
            shape = {'input_voltage': lambda at: (0 if cut(at) else wave(at) - 4, wave(at), wave(at) + 3),
                     'charge': lambda at: (58 if cut(at) else 100, 99 if cut(at) else 100, 100),
                     'battery_voltage': lambda at: (11.1 if cut(at) else 13.6, 13.7, 13.8),
                     'load': lambda at: (55, 56, 57),
                     'runtime': lambda at: (353 if cut(at) else 607, 607, 607)}
            values = next(shape[name] for name in shape if name in text)
            result = [{'metric': {'rollup': label}, 'values': [[at, str(values(at)[place])] for at in points]}
                      for place, label in enumerate(('min', 'avg', 'max'))]
        else:
            # Like the real database, one point at the start of a cut holds the last reading before it.
            value = '1' if 'charge' not in text else str(self.before) if start == end else '58'
            result = [{'metric': {}, 'values': [[at, value] for at in points]}] if value != 'None' else []
        self.answer(result if points else [])

    def answer(self, result):
        body = json.dumps({'data': {'result': result}}).encode()
        self.send_response(500 if FakeDatabase.broken else 200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Quiet(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


def start(handler):
    server = Quiet(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


folder = tempfile.TemporaryDirectory()
events = Path(folder.name) / 'events.log'
(Path(folder.name) / 'password').write_text('test')
config = Path(folder.name) / 'config.toml'
config.write_text(f'''
ups = "office"
nut_port = {start(FakeUps)}
database = "http://127.0.0.1:{start(FakeDatabase)}"
events_log = "{events}"
server_name = "the Pi"
shutdown_delay = 5
[machines]
"File server" = ["{FILES}"]
"Media server" = ["{MEDIA}"]
"the office Mac" = ["192.0.2.20", "{MAC}"]
[others]
"Laptop" = "Warning only"
"Router, switch, Wi-Fi, Pi" = "Run until empty"
''')
os.environ.update(CREDENTIALS_DIRECTORY=folder.name, UPS_CONFIG=str(config))
spec = importlib.util.spec_from_file_location('page', ROOT / 'src/ups-page.py')
page = importlib.util.module_from_spec(spec)
spec.loader.exec_module(page)


def log(*entries):
    events.write_text(''.join(datetime.datetime.fromtimestamp(at).astimezone().strftime('%Y-%m-%dT%H:%M:%S%z') + f' {event} ups.status=X\n'
                              for at, event in entries))


def ups(**changes):
    for name, value in dict(dict(status='OL', charge=100, runtime=607, volts=236, clients=[FILES, MEDIA, MAC], alive=True), **changes).items():
        setattr(FakeUps, name, value)


class Tests(unittest.TestCase):
    def setUp(self):
        ups()
        log()
        FakeDatabase.broken, FakeDatabase.days, FakeDatabase.before = False, 4, 100
        page.SHUTDOWN_DELAY = 5
        page.monitor, page.database = self.monitor, self.database = page.Monitor(), page.Database()
        self.now, self.wall = time.monotonic(), time.time()

    def at(self, seconds, **changes):
        """Poll once at this many seconds into the test and return the status."""
        ups(**changes)
        self.monitor.poll(self.now + seconds)
        return self.monitor.status(self.now + seconds)

    def machines(self, seconds):
        return dict(self.monitor.status(self.now + seconds)['machines'])

    def test_power_cut_from_start_to_end(self):
        two = [FILES, MEDIA]
        self.assertEqual(self.at(0, clients=two)['state'], 'mains')
        self.assertEqual(self.machines(0)['the office Mac'], 'absent')
        self.assertEqual(self.monitor.status(self.now)['model'], 'Example Simulated UPS')
        self.at(2, clients=two, status='OB DISCHRG', charge=95)
        self.assertEqual(self.machines(3), {'File server': 'waiting', 'Media server': 'waiting', 'the office Mac': 'absent'})
        self.assertEqual(self.machines(8)['File server'], 'stopping')
        status = self.at(50, clients=[MEDIA], status='OB DISCHRG LB', charge=9)
        self.assertEqual((status['state'], round(status['elapsed']), status['charge']), ('battery', 48, 9))
        self.assertEqual([charge for _, charge in status['trace']], [95, 9])
        self.assertEqual(dict(status['machines'])['File server'], 'gone')
        self.assertEqual(dict(self.at(70, clients=[MEDIA], status='OB LB')['machines'])['Media server'], 'stuck')

    def test_machine_still_on_after_three_minutes(self):
        self.at(0)
        self.at(2, status='OB')
        self.assertEqual(dict(self.at(170, status='OB')['machines'])['File server'], 'stopping')
        self.assertEqual(dict(self.at(190, status='OB')['machines'])['File server'], 'stuck')

    def test_returning_mains_does_not_cancel_a_started_shutdown(self):
        self.at(0)
        self.at(2, status='OB')
        status = self.at(12)
        self.assertEqual((status['state'], status['elapsed'], round(status['restored_after']), status['trace']), ('mains', None, 10, []))
        self.assertEqual(set(self.machines(12).values()), {'settling'})
        self.assertEqual(dict(self.at(30, clients=[MEDIA, MAC])['machines'])['File server'], 'absent')
        self.assertEqual(dict(self.at(200)['machines'])['File server'], 'ready')
        status = self.at(700)
        self.assertEqual((set(dict(status['machines']).values()), status['restored_after']), ({'ready'}, None))

    def test_very_short_cut_leaves_machines_ready(self):
        self.at(0)
        self.at(2, status='OB')
        self.assertEqual(set(dict(self.at(4)['machines']).values()), {'ready'})

    def test_page_started_during_a_cut(self):
        log((self.wall - 90, 'ONBATT'))
        status = self.at(0, status='OB', clients=[FILES])
        self.assertAlmostEqual(status['elapsed'], 90, delta=1.5)
        self.assertTrue(status['start_known'])
        self.assertEqual(dict(status['machines'])['Media server'], 'absent')

    def test_cut_from_before_the_last_boot_is_not_reused(self):
        log((time.time() - time.monotonic() - 3600, 'ONBATT'))
        status = self.at(0, status='OB')
        self.assertLess(status['elapsed'], 1)
        self.assertFalse(status['start_known'])

    def test_lost_contact_never_looks_like_mains(self):
        self.assertEqual(self.monitor.status()['state'], 'lost')
        self.at(0)
        self.at(5, alive=False)
        self.assertEqual(self.monitor.status(self.now + 9)['state'], 'mains')
        self.assertEqual(self.monitor.status(self.now + 11)['state'], 'lost')
        self.assertEqual(set(self.machines(11).values()), {'unknown'})

    def test_lost_contact_during_a_cut_keeps_the_advice(self):
        self.at(0)
        self.at(2, status='OB')
        status = self.monitor.status(self.now + 22)
        self.assertEqual((status['state'], round(status['elapsed'])), ('lost', 20))
        self.assertEqual(set(self.machines(22).values()), {'stopping'})

    def test_failed_client_list_is_unknown_not_ready(self):
        self.at(0)
        working = page.read_clients
        page.read_clients = lambda: 1 / 0
        try:
            self.assertEqual(set(dict(self.at(20)['machines']).values()), {'unknown'})
        finally:
            page.read_clients = working

    def test_wall_clock_steps_do_not_matter(self):
        self.at(0)
        self.at(2, status='OB')
        real = time.time
        for step in (-86400, 86400):
            page.time.time = lambda: real() + step
            try:
                status = self.monitor.status(self.now + 20)
            finally:
                page.time.time = real
            self.assertEqual((status['state'], round(status['elapsed'])), ('lost', 18))

    def test_serious_flags_are_never_an_all_clear(self):
        for flags in ('OFF', 'OL OFF', 'OL FSD', 'BYPASS', ''):
            self.assertEqual(self.at(0, status=flags)['state'], 'problem', flags)
        self.assertEqual(self.at(1, status='FSD OB LB')['state'], 'battery')
        self.assertEqual(set(dict(self.at(2, status='OL FSD')['machines']).values()), {'settling'})

    def test_event_log(self):
        log((1000, 'ONBATT'), (1005, 'COMMBAD'), (1025, 'ONLINE'), (1030, 'ONLINE'), (2000, 'ONBATT'), (3000, 'ONBATT'), (2900, 'ONLINE'))
        with events.open('a') as file:
            file.write('garbage\n\n2026-99-99 ONLINE\n')
        self.assertEqual(page.read_cuts(), [[1000, 1025], [2000, None], [3000, 3000]])

    def test_history(self):
        two_days = self.wall - 2 * 86400
        log((self.wall - 40 * 86400, 'ONBATT'), (self.wall - 40 * 86400 + 9, 'ONLINE'), (two_days, 'ONBATT'), (two_days + 25, 'ONLINE'))
        self.at(0)
        page.cut_history()
        self.assertTrue(self.database.refresh())
        result = page.cut_history()
        kinds = [kind for _, kind in result['days']]
        self.assertEqual((len(kinds), kinds.count('cut'), kinds[0], kinds[-1]), (30, 1, 'none', 'ok'))
        self.assertEqual([(cut['state'], cut['from'], cut['low']) for cut in result['cuts']], [('ended', 100, 58)])

    def test_cut_that_starts_without_a_full_battery(self):
        start = self.wall - 2 * 86400
        log((start, 'ONBATT'), (start + 25, 'ONLINE'))
        for before in (71, None):
            FakeDatabase.before = before
            page.cut_history()
            self.assertTrue(self.database.refresh())
            self.assertEqual([(cut['from'], cut['low']) for cut in page.cut_history()['cuts']], [(before, 58)])
            self.database.cache.clear()

    def test_cut_without_an_end_is_not_shown_as_running(self):
        log((self.wall - 3 * 86400, 'ONBATT'))
        self.at(0)
        result = page.cut_history()
        self.assertEqual([cut['state'] for cut in result['cuts']], ['unknown'])
        self.assertEqual([kind for _, kind in result['days']].count('cut'), 1)
        self.at(2, status='OB')
        self.assertEqual([cut['state'] for cut in page.cut_history()['cuts']], ['now', 'unknown'])

    def test_history_agrees_with_live_status_before_the_log_catches_up(self):
        self.at(0)
        self.at(2, status='OB')
        self.assertEqual([e['state'] for e in page.chart_history('1h')['events']], ['now'])
        log((time.time() - 1, 'ONBATT'))
        self.assertEqual([cut['state'] for cut in page.cut_history()['cuts']], ['now'])
        self.assertEqual([e['state'] for e in self.chart('1h')['events']], ['now'])
        self.at(4)
        self.assertEqual([cut['state'] for cut in page.cut_history()['cuts']], ['ended'])
        pending = page.chart_history('1h')
        event, = pending['events']
        self.assertEqual((event['state'], event['estimated_end']), ('ended', True))
        self.assertTrue(pending['charge_pending'])
        self.assertFalse(any(isinstance(key, tuple) for key in self.database.wanted))
        log((time.time() - 1, 'ONBATT'), (time.time(), 'ONLINE'))
        confirmed, = self.chart('1h')['events']
        self.assertNotIn('estimated_end', confirmed)
        self.assertEqual(confirmed['low'], 58)

    def test_silent_ups_cannot_confirm_an_ongoing_cut(self):
        self.at(0)
        log((self.wall - 5, 'ONBATT'))
        self.at(2, status='OB')
        with patch.object(time, 'monotonic', return_value=self.now + 3 + page.CONTACT_GRACE):
            self.assertEqual(self.monitor.status()['state'], 'lost')
            self.assertEqual(page.chart_history('1h')['events'][0]['state'], 'unknown')
            self.assertEqual(page.cut_history()['cuts'][0]['state'], 'unknown')
        self.at(20, status='OB')
        self.assertEqual(page.chart_history('1h')['events'][0]['state'], 'now')

    def test_new_recovery_does_not_close_an_unrelated_open_cut(self):
        log((self.wall - 360, 'ONBATT'))
        self.at(0)
        self.at(2, status='OB')
        self.at(4)
        event, = page.chart_history('1h')['events']
        self.assertEqual((event['state'], event['end']), ('unknown', None))

    def test_clock_rollback_keeps_the_live_cut_in_the_list(self):
        self.at(0)
        self.at(2, status='OB')
        with patch.object(time, 'time', return_value=self.wall - 120):
            self.assertEqual(page.chart_history('1h')['events'][0]['state'], 'now')

    def test_database_backoff_after_one_timeout(self):
        for i in range(100):
            self.database.get((i, i + 1), lambda data: 60)
        self.database.wake.clear()
        with patch.object(self.database, 'read', side_effect=TimeoutError) as read:
            self.assertFalse(self.database.refresh())
            self.assertEqual(read.call_count, 1)
        self.assertTrue(self.database.wake.is_set())

    def test_charge_reads_are_shared_and_yield_to_new_charts(self):
        db = self.database
        cuts = [(i, i + 1) for i in range(100)]
        for key in cuts:
            db.get(key, lambda data: 60)
        seen = []

        def read(name):
            seen.append(name)
            if len(seen) == 1:
                # Another request arrives while the first lookup is in flight.
                for key in cuts:
                    db.get(key, lambda data: 60)
                db.get('1h', lambda data: 60)
            return {}

        with patch.object(db, 'read', side_effect=read):
            self.assertTrue(db.refresh())
            self.assertEqual(seen[1], '1h')
            self.assertLess(len(seen), len(cuts))
            for _ in range(10):
                db.refresh()
        self.assertCountEqual(seen, cuts + ['1h'])

    def test_database_failure_keeps_power_cuts(self):
        log((self.wall - 50, 'ONBATT'), (self.wall - 25, 'ONLINE'))
        FakeDatabase.broken = True
        result = page.cut_history()
        self.assertFalse(self.database.refresh())
        self.assertEqual((len(result['cuts']), page.chart_history('24h')['charts']), (1, None))
        event, = page.chart_history('24h')['events']
        self.assertEqual((event['end'] - event['start'], event['from'], event['low']), (25, None, None))

    def test_return_in_log_before_next_poll_does_not_duplicate_cut(self):
        self.at(0)
        self.at(2, status='OB')
        now = self.monitor.good_wall
        log((now - 5, 'ONBATT'), (now, 'ONLINE'))
        self.assertEqual([e['state'] for e in page.chart_history('1h')['events']], ['ended'])

    def test_charts(self):
        for name in page.RANGES:
            self.assertIsNone(page.chart_history(name)['charts'])
            self.assertTrue(self.database.refresh())
            result = page.chart_history(name)
            self.assertLess(result['age'], 5)
            self.assertEqual(set(result['charts']), {'mains', 'charge', 'battery', 'load', 'runtime'})
            self.assertLess(len(result['charts']['mains']['avg']), 402)
        self.assertEqual(min(value for _, value in result['charts']['charge']['min']), 58)

    def chart(self, name):
        page.chart_history(name)
        self.assertTrue(self.database.refresh())
        return page.chart_history(name)

    def test_chart_events_keep_exact_times_and_separate_recoveries(self):
        start = int(self.wall) - 100
        log((start, 'ONBATT'), (start + 1, 'COMMBAD'), (start + 2, 'LOWBATT'),
            (start + 3, 'ONLINE'), (start + 6, 'COMMOK'), (start + 8, 'REPLBATT'),
            (start + 10, 'FSD'), (start + 20, 'ONBATT'), (start + 30, 'unknown'))
        chart = self.chart('30d')
        self.assertGreater(chart['step'], 3)
        self.assertEqual([(e['type'], e['start'], e['end']) for e in chart['events']], [
            ('ONBATT', start, start + 3), ('COMMBAD', start + 1, start + 6),
            ('LOWBATT', start + 2, None), ('REPLBATT', start + 8, None),
            ('FSD', start + 10, None), ('ONBATT', start + 20, None)])

    def test_chart_events_follow_the_plotted_window(self):
        start = int(self.wall) - 3600
        log((start - 90, 'ONBATT'), (start - 60, 'ONLINE'),
            (start - 30, 'ONBATT'), (start + 30, 'ONLINE'), (self.wall + 60, 'REPLBATT'))
        chart = self.chart('1h')
        self.assertEqual(chart['end'] - chart['start'], 3600)
        self.assertEqual(chart['events'], [{'type': 'ONBATT', 'start': start - 30, 'end': start + 30,
                                           'state': 'ended', 'from': 100, 'low': 58}])
        self.assertEqual(len(self.chart('24h')['events']), 2)

    def test_stale_readings_do_not_stretch_the_selected_range(self):
        chart = self.chart('1h')
        end = chart['end']
        log((end - 3500, 'ONBATT'), (end - 3450, 'ONLINE'), (end + 120, 'LOWBATT'))
        for delay in (180, 43200):
            with patch.object(time, 'time', return_value=end + delay):
                current = page.chart_history('1h')
            self.assertEqual((current['start'], current['end']), (end + delay - 3600, end + delay))
            self.assertEqual(len(current['events']), int(delay == 180))
            points = current['charts']['mains']['avg']
            self.assertEqual(points, [p for p in chart['charts']['mains']['avg'] if p[0] >= current['start']])

    def test_chart_events_are_not_limited_to_eight_cuts_or_thirty_days(self):
        FakeDatabase.days = 400
        starts = [int(self.wall) - days * 86400 for days in (40, 10, 9, 8, 7, 6, 5, 4, 3, 2)]
        log(*(entry for t in starts for entry in ((t, 'ONBATT'), (t + 1, 'ONLINE'))))
        self.assertEqual(len(page.cut_history()['cuts']), 8)
        year = self.chart('1y')
        self.assertEqual([e['start'] for e in year['events']], starts)
        self.assertEqual([(e['from'], e['low']) for e in year['events']], [(100, 58)] * len(starts))
        self.assertEqual([e['start'] for e in self.chart('30d')['events']], starts[1:])

    def test_new_events_and_charge_do_not_wait_for_cached_charts(self):
        self.assertEqual(self.chart('7d')['events'], [])
        start = int(self.wall) - 300
        log((start, 'ONBATT'), (start + 25, 'ONLINE'), (start + 30, 'REPLBATT'))
        FakeDatabase.before = 73
        pending = page.chart_history('7d')
        self.assertTrue(pending['charge_pending'])
        self.assertEqual(len(pending['events']), 2)
        self.assertTrue(self.database.refresh())
        ready = page.chart_history('7d')
        self.assertFalse(ready['charge_pending'])
        cut, warning = ready['events']
        self.assertEqual((cut['from'], cut['low']), (73, 58))
        self.assertNotIn('low', warning)
        self.assertEqual(page.cut_history()['cuts'][0]['from'], 73)

    def test_events_with_partial_or_missing_charge(self):
        FakeDatabase.before = None
        start = int(self.wall) - 300
        log((start, 'ONBATT'), (start + 5, 'ONLINE'), (start + 10, 'ONBATT'))
        ended, unknown = self.chart('1h')['events']
        self.assertEqual((ended['from'], ended['low']), (None, 58))
        self.assertEqual((unknown['state'], unknown['from'], unknown['low']), ('unknown', None, None))

    def test_missing_charge_is_retried_without_invalidating_daily_summary(self):
        page.cut_history()
        self.assertTrue(self.database.refresh())
        start = int(self.wall) - 600
        log((start, 'ONBATT'), (start + 25, 'ONLINE'))
        FakeDatabase.before = None
        pending = page.cut_history()
        self.assertIsNotNone(pending['age'])
        self.assertTrue(pending['charge_pending'])
        self.assertTrue(self.database.refresh())
        self.assertIsNone(page.cut_history()['cuts'][0]['from'])
        FakeDatabase.before = 77
        with patch.object(time, 'monotonic', return_value=self.now + 310):
            page.cut_history()
            self.assertTrue(self.database.refresh())
            ready = page.cut_history()
        self.assertFalse(ready['charge_pending'])
        self.assertEqual(ready['cuts'][0]['from'], 77)

    def test_chart_readings_survive_missing_event_log(self):
        self.assertEqual(self.chart('7d')['events'], [])
        events.unlink()
        chart = self.chart('1h')
        self.assertIsNone(chart['events'])
        self.assertFalse(chart['recording'])
        self.assertTrue(chart['charts']['mains']['avg'])

    def test_ranges_longer_than_the_history_show_the_same_detail(self):
        week, month, year = (self.chart(name) for name in ('7d', '30d', '1y'))
        self.assertEqual((week['step'], month['step'], year['step']), (900, 900, 900))
        self.assertAlmostEqual(week['since'], self.wall - 4 * 86400, delta=3)
        self.assertAlmostEqual(len(week['charts']['mains']['avg']), len(year['charts']['mains']['avg']), delta=1)
        self.assertIsNone(self.chart('24h')['since'])

    def test_detail_with_a_full_year(self):
        FakeDatabase.days = 400
        steps = {name: self.chart(name) for name in page.RANGES}
        self.assertEqual([chart['step'] for chart in steps.values()], [30, 300, 1800, 7200, 86400])
        self.assertEqual({chart['since'] for chart in steps.values()}, {None})

    def test_empty_database(self):
        FakeDatabase.days = 0
        self.assertIsNone(self.chart('7d')['since'])
        FakeDatabase.days = 4
        self.database.cache['7d'] = self.database.cache['7d'][0], time.monotonic() - 4
        self.assertTrue(self.chart('7d')['charts']['mains'])

    def test_settings_cannot_break_out_of_the_script(self):
        page.CONFIG['server_name'] = '</script><b>'
        try:
            self.assertNotIn(b'</script><b>', page.page())
        finally:
            page.CONFIG['server_name'] = 'the Pi'
        self.assertIn(b'"server": "the Pi"', page.PAGE)
        self.assertNotIn(b'/*SETTINGS*/', page.PAGE)

    def test_example_settings_are_valid(self):
        text = (ROOT / 'config.example.toml').read_text()
        self.assertEqual(page.ups.tomllib.loads(text), {'ups': 'ups', 'machines': {}, 'others': {}})
        # Also with every optional line switched on.
        lines = [line[2:] if line.startswith('# ') and ' = ' in line and line[2] in '"abcdefghijklmnopqrstuvwxyz' else line for line in text.splitlines()]
        full = page.ups.tomllib.loads('\n'.join(lines))
        self.assertEqual((full['port'], len(full['machines']), len(full['others'])), (9000, 2, 1))

    def test_low_battery_starts_at_20_percent(self):
        self.assertFalse(self.at(0, status='OB', charge=21)['low'])
        self.assertTrue(self.at(1, status='OB', charge=20)['low'])
        self.assertTrue(self.at(2, status='OB LB', charge=60)['low'])
        self.assertFalse(self.at(3, charge=None)['low'])

    def test_unreadable_log_is_not_a_clean_record(self):
        events.unlink()
        self.assertIsNone(page.cut_history()['cuts'])
        self.assertFalse(page.cut_history()['recording'])
        self.assertTrue(self.database.refresh(), 'charts must not wait for a log that does not exist')

    def test_machines_that_wait_for_a_low_battery(self):
        page.SHUTDOWN_DELAY = None
        self.at(0)
        self.at(2, status='OB')
        status = self.at(900, status='OB')
        self.assertEqual((set(dict(status['machines']).values()), status['timed']), ({'waiting'}, False))
        self.assertEqual(dict(self.at(910, status='OB LB', charge=9)['machines'])['File server'], 'stopping')
        self.assertEqual(dict(self.at(980, status='OB LB', charge=9)['machines'])['File server'], 'stuck')
        self.assertEqual(set(self.machines_after_mains(990)), {'settling'})

    def machines_after_mains(self, seconds):
        return dict(self.at(seconds)['machines']).values()

    def test_mains_back_before_a_low_battery_leaves_machines_ready(self):
        page.SHUTDOWN_DELAY = None
        self.at(0)
        self.at(2, status='OB')
        self.at(600, status='OB')
        self.assertEqual(set(self.machines_after_mains(602)), {'ready'})

    def test_long_delay_is_respected(self):
        page.SHUTDOWN_DELAY = 600
        self.at(0)
        self.at(2, status='OB')
        self.assertEqual(dict(self.at(400, status='OB')['machines'])['File server'], 'waiting')
        self.assertEqual(dict(self.at(610, status='OB')['machines'])['File server'], 'stopping')
        self.assertEqual(dict(self.at(790, status='OB')['machines'])['File server'], 'stuck')

    def test_a_disconnected_machine_stays_disconnected(self):
        self.at(0)
        self.at(2, status='OB')
        self.at(20, status='OB', clients=[MEDIA])
        self.assertEqual(self.machines(60)['File server'], 'gone')

    def test_wrong_settings_are_named(self):
        for line, name in (('ups = 3', 'ups'), ('port = "9000"', 'port'), ('server_name = ""', 'server_name'), ('mains_volts = [253, 230, 207]', 'mains_volts'),
                           ('[machines]\n"File server" = "192.0.2.10"', 'machines'), ('[others]\nRouter = 1', 'others'), ('prot = 1', 'prot'), ('ups = ', 'Cannot read')):
            path = Path(folder.name) / 'wrong.toml'
            path.write_text(line if line.startswith('ups') else 'ups = "ups"\n' + line)
            with self.assertRaises(SystemExit) as caught:
                page.ups.load(path)
            self.assertIn(name, str(caught.exception))
        with self.assertRaises(SystemExit):
            page.ups.load('/nonexistent')

    def test_http_and_connection_limit(self):
        server = page.Server(('127.0.0.1', 0), page.Handler)
        threading.Thread(target=server.serve_forever, args=(.05,), daemon=True).start()
        port = server.server_address[1]
        base = f'http://127.0.0.1:{port}'
        with urllib.request.urlopen(base + '/?x=1') as answer:
            html = answer.read()
            self.assertIn(b'<title>UPS</title>', html)
            self.assertIn(b'href="/favicon.svg"', html)
            self.assertIn("default-src 'none'", answer.headers['Content-Security-Policy'])
            self.assertIn("img-src 'self'", answer.headers['Content-Security-Policy'])
        with urllib.request.urlopen(base + '/favicon.svg') as answer:
            self.assertEqual(answer.headers.get_content_type(), 'image/svg+xml')
            self.assertEqual(answer.read(), (ROOT / 'favicon.svg').read_bytes())
        for request, code in ((base + '/etc/passwd', 404), (base + '/../ups-page.py', 404), (base + '/api/charts/2h', 404), (urllib.request.Request(base, data=b'x'), 501)):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request)
            self.assertEqual(caught.exception.code, code)
            caught.exception.close()
        slow = [socket.create_connection(('127.0.0.1', port)) for _ in range(server.PER_ADDRESS)]
        time.sleep(.2)
        with self.assertRaises(OSError):
            urllib.request.urlopen(base + '/api/status', timeout=2)
        for connection in slow:
            connection.close()
        time.sleep(.2)
        with urllib.request.urlopen(base + '/api/status', timeout=2) as answer:
            self.assertIn('state', json.load(answer))
        server.shutdown()
        server.server_close()


def demo(state):
    past = time.time() - 40000  # The same power cut as in the charts of FakeDatabase.
    log((past, 'ONBATT'), (past + 25, 'ONLINE'))
    two, monitor = [FILES, MEDIA], page.monitor
    ups(clients=two)
    monitor.poll()
    cut = dict(status='OB DISCHRG', charge=95, runtime=577, volts=0)
    changes = {'charging': dict(status='OL CHRG', charge=59, runtime=353), 'battery': cut, 'lostcut': cut, 'stuck': dict(cut, charge=40, clients=[MEDIA]),
               'low': dict(cut, status='OB DISCHRG LB', charge=9, runtime=50, clients=[]), 'lost': dict(alive=False), 'restored': cut,
               'off': dict(status='OL OFF'), 'forced': dict(status='OL FSD'), 'replace': dict(status='OL RB OVER')}.get(state, {})
    ups(**dict(dict(clients=two), **changes))
    if 'volts' in changes:
        monitor.poll()
        monitor.since -= 300 if state == 'stuck' else 20
        monitor.since_wall -= 300 if state == 'stuck' else 20
        log((past, 'ONBATT'), (past + 25, 'ONLINE'), (monitor.since_wall, 'ONBATT'))
    if state == 'restored':
        ups(status='OL CHRG', charge=58, runtime=353, clients=[MEDIA])
    if state in ('lost', 'lostcut'):
        ups(alive=False)
        monitor.good -= 60
        monitor.good_wall -= 60
    if state == 'battery':
        def drain():
            for charge in range(95, -1, -1):
                ups(status='OB DISCHRG' + ' LB' * (charge <= 10), charge=charge, runtime=charge * 6, volts=0,
                    clients=two if charge > 85 else two[1:] if charge > 75 else [])
                time.sleep(float(os.environ.get('DEMO_STEP', 1)))
            print('The battery is empty, so the simulated server is off. Run the demo again to restart it.')
            os._exit(0)
        threading.Thread(target=drain, daemon=True).start()
    page.serve('127.0.0.1', int(os.environ.get('PAGE_PORT', 9900)))


if __name__ == '__main__':
    demo(sys.argv[2]) if sys.argv[1:2] == ['demo'] else unittest.main()
