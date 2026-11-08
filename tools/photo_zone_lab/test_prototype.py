"""Local prototype boundaries and read-only snapshot regression tests."""
import base64
import copy
import json
import http.client
import threading
import struct
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from tools.photo_zone_lab import prototype as p


def snapshot():
    now = time.time()
    context = {'mid': 'demo', 'frame_id': 'demo-floor', 'revision': {'v': 1}}
    return {'scene': {**context, 'units': 'mm', 'bounds': {'min_x': -2000, 'max_x': 2000, 'min_y': -2000, 'max_y': 2000}, 'layers': {}, 'angle_deg': 0},
            'observation': {'instance_id': 'test', 'connection_generation': 1, 'sequence': 1, 'generated_at': now, 'connected': True, 'current_action': None, 'unreconciled': False, 'map': context,
                            'readings': {'position': {'value': {'x': 100, 'y': 200, 'a': 90}, 'fresh': True, 'received_at': now, 'source': 'fixture'}, 'state': {'value': 'idle', 'fresh': True, 'received_at': now}}, 'state': {}},
            'heading': {'convention': 'math_ccw_degrees', 'provenance': 'synthetic fixture'}}


class SnapshotTests(unittest.TestCase):
    def test_pose_and_context(self):
        s = snapshot()
        result = p.adapt_snapshot(s, {'captured_at': s['observation']['generated_at'], 'stationary_confirmed': True})
        self.assertAlmostEqual(result['T_map_robot'][0][0], 0)
        self.assertAlmostEqual(result['T_map_robot'][1][0], 1)
        self.assertEqual(result['map_context'], s['observation']['map'])

    def test_context_freshness_stationary_and_time_rejected(self):
        for change in ('context', 'stale', 'moving', 'capture', 'confirmation', 'heading', 'nonfinite'):
            with self.subTest(change=change):
                s = snapshot(); c = {'captured_at': s['observation']['generated_at'], 'stationary_confirmed': True}
                if change == 'context': s['scene']['revision'] = {'v': 2}
                if change == 'stale': s['observation']['readings']['position']['fresh'] = False
                if change == 'moving': s['observation']['current_action'] = 'move'
                if change == 'capture': c['captured_at'] -= 3600
                if change == 'confirmation': c['stationary_confirmed'] = False
                if change == 'heading': s.pop('heading')
                if change == 'nonfinite': s['observation']['readings']['position']['value']['x'] = True
                with self.assertRaises(ValueError): p.adapt_snapshot(s, c)

    def test_confirmed_interval_for_historical_photo(self):
        s = snapshot(); t = s['observation']['generated_at']
        p.adapt_snapshot(s, {'captured_at': t-3600, 'stationary_confirmed': True, 'stationary_interval': [t-3601,t+1]})

    def test_motion_uncertainty_and_docked_pose_rejected(self):
        for motion in ({'active': True}, {'active': False, 'settled': False, 'timeout': True}, {'active': False, 'settled': True, 'refresh_errors': ['pose']}):
            s = snapshot(); s['observation']['state']['motion'] = motion
            with self.assertRaises(ValueError): p.adapt_snapshot(s, {'captured_at': s['observation']['generated_at'], 'stationary_confirmed': True})
        for state in ('docked', 'charging'):
            s = snapshot(); s['observation']['readings']['state']['value'] = state
            with self.assertRaises(ValueError): p.adapt_snapshot(s, {'captured_at': s['observation']['generated_at'], 'stationary_confirmed': True})

    def test_png_exif_rejected(self):
        raw = b'\x89PNG\r\n\x1a\n' + struct.pack('>I',13) + b'IHDR' + struct.pack('>II',100,100) + bytes(9)
        raw += struct.pack('>I',4) + b'eXIf' + bytes(8)
        with self.assertRaisesRegex(ValueError,'orientation'): p.image_dimensions(raw)

    def test_snapshot_time_span_and_layer_validation(self):
        s = snapshot(); t = s['observation']['generated_at']
        s['observation']['readings']['position']['received_at'] = t-20
        with self.assertRaises(ValueError): p.adapt_snapshot(s, {'captured_at': t-20, 'stationary_confirmed': True, 'stationary_interval': [t-21,t-19]})
        for layer in ([{}], [{'points': [[0,True],[1,2]]}], 'wrong'):
            s = snapshot(); s['scene']['layers']['outline'] = layer
            with self.assertRaises(ValueError): p.adapt_snapshot(s, {'captured_at': s['observation']['generated_at'], 'stationary_confirmed': True})
        with self.assertRaises(ValueError): p.epoch('2026-11-04T14:30:00')

    def test_gateway_destination(self):
        for url in ('http://example.com', 'http://127.0.0.1:8000/actions', 'https://127.0.0.1', 'http://user:pw@127.0.0.1'):
            with self.subTest(url=url), self.assertRaises(ValueError): p.validate_gateway(url)
        self.assertEqual(p.validate_gateway('http://127.0.0.1:8000'), 'http://127.0.0.1:8000')

    def test_gateway_reads_only_and_bounds(self):
        s = snapshot(); paths = []
        def read(url):
            paths.append(url)
            return s['scene'] if url.endswith('/map') else s['observation']
        with patch.object(p, 'read_json_url', side_effect=read):
            result = p.read_snapshot('http://127.0.0.1:8000')
        self.assertEqual(paths, ['http://127.0.0.1:8000/api/observation', 'http://127.0.0.1:8000/api/map'])
        self.assertEqual(result['observation'], s['observation'])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = p.make_server(0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join()

    def request(self, path, data=None, headers=None):
        req = urllib.request.Request(self.url+path, data=None if data is None else json.dumps(data).encode(), headers={'Content-Type': 'application/json', **(headers or {})})
        return urllib.request.urlopen(req)

    def test_allowlist_and_request_boundaries(self):
        self.assertEqual(self.request('/').status, 200)
        self.assertEqual(self.request('/viewport.js').status, 200)
        for path, data, headers, code in [('/.env',None,None,404),('/api/zone',{},None,400),('/api/align',{}, {'Origin':'https://elsewhere.example'},403),('/',None,{'Host':'evil.example'},403)]:
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as cm:
                self.request(path,data,headers)
            self.assertEqual(cm.exception.code,code); cm.exception.close()
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port)
        conn.putrequest('POST','/api/align'); conn.putheader('Content-Length',str(p.MAX_BODY+1)); conn.endheaders()
        response = conn.getresponse(); self.assertEqual(response.status,413); response.read(); conn.close()

    def test_demo_through_http_and_export(self):
        demo = json.load(self.request('/api/demo'))
        alignment = json.load(self.request('/api/align', demo))
        self.assertEqual(alignment['image']['width'], demo['camera']['width'])
        record = json.load(self.request('/api/zone', {**demo, 'polygon_pixels': demo['demo_polygon_pixels']}))
        self.assertEqual(record['map_context'], demo['snapshot']['observation']['map'])
        self.assertFalse(record['execution']['supported'])
        self.assertEqual(record['alignment']['physical_accuracy'], 'unmeasured')
        for actual, expected in zip(record['polygon_mm'],demo['demo_expected_floor_mm']):
            self.assertLess(sum((a-b)**2 for a,b in zip(actual,expected))**.5,20)
        self.assertEqual(record['image']['sha256'], alignment['image']['sha256'])
        self.assertEqual(record['status'], 'draft')

    def test_api_validation_rejects_invalid_inputs(self):
        demo = json.load(self.request('/api/demo'))
        for change in ('dimensions','transform','context','timestamp','polygon','missingmarker','oversizedimage'):
            with self.subTest(change=change):
                data = copy.deepcopy(demo); data['polygon_pixels'] = demo['demo_polygon_pixels']
                if change == 'dimensions': data['camera']['width'] += 1
                if change == 'transform': data['reference']['T_robot_marker'][0][0] = 2
                if change == 'context': data['snapshot']['scene']['mid'] = 'other'
                if change == 'timestamp': data['capture']['captured_at'] = True
                if change == 'polygon': data['polygon_pixels'] = [[0,0],[1,1],[2,2]]
                if change == 'missingmarker': data['reference']['marker_id'] = 42
                if change == 'oversizedimage':
                    raw = b'\x89PNG\r\n\x1a\n' + struct.pack('>I',13) + b'IHDR' + struct.pack('>II',100000,100000) + bytes(9)
                    data['image'] = base64.b64encode(raw).decode()
                with self.assertRaises(urllib.error.HTTPError) as cm: self.request('/api/zone', data)
                self.assertEqual(cm.exception.code,400); cm.exception.close()

    def test_bad_images(self):
        for value in ('invalid', base64.b64encode(b'not an image').decode()):
            with self.assertRaises(ValueError): p.decode_image(value)

if __name__ == '__main__': unittest.main()
