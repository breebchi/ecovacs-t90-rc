#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["opencv-python-headless==5.0.0.93"]
# ///
"""Loopback-only photo/marker/map prototype. No robot command API is used."""
import argparse
import base64
import binascii
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

os.environ.setdefault('OPENCV_IO_MAX_IMAGE_PIXELS', '16000000')
import cv2
import numpy as np

if __package__:
    from . import geometry as g
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import geometry as g

ROOT = Path(__file__).resolve().parent
MAX_BODY = 24 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_FETCH = 8 * 1024 * 1024


def number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f'{label} must be a finite number')
    return value


def epoch(value):
    if isinstance(value, str):
        from datetime import datetime
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                raise ValueError('timestamp needs a timezone')
            value = stamp.timestamp()
        except (ValueError, OverflowError) as exc:
            raise ValueError('use a Unix timestamp or ISO timestamp with timezone') from exc
    return number(value, 'timestamp')


def adapt_snapshot(snapshot, capture):
    if not isinstance(snapshot, dict) or not isinstance(capture, dict):
        raise ValueError('load a matched scene/observation snapshot and capture information')
    scene, obs = snapshot.get('scene', {}), snapshot.get('observation', {})
    context = {key: scene.get(key) for key in ('mid', 'frame_id', 'revision')}
    if (not isinstance(context['mid'], str) or not context['mid'] or not isinstance(context['frame_id'], str)
            or not context['frame_id'] or not isinstance(context['revision'], dict)
            or context != obs.get('map')):
        raise ValueError('scene and observation must have the same map identity, frame and revision')
    if scene.get('units') != 'mm':
        raise ValueError('map scene must use millimetres')
    bounds = scene.get('bounds', {})
    values = [number(bounds.get(k), 'map bounds') for k in ('min_x','min_y','max_x','max_y')]
    if values[2] <= values[0] or values[3] <= values[1] or not isinstance(scene.get('layers'), dict):
        raise ValueError('invalid map scene bounds/layers')
    for name in ('outline','room'):
        entries = scene['layers'].get(name,[])
        if not isinstance(entries,list) or len(entries)>5000: raise ValueError('invalid map layer entries')
        for entry in entries:
            points = entry.get('points') if isinstance(entry,dict) else None
            if not isinstance(points,list) or not 2 <= len(points) <= 100000: raise ValueError('map layer needs coordinate pairs')
            for point in points:
                if not isinstance(point,list) or len(point)!=2: raise ValueError('map layer needs coordinate pairs')
                for coordinate in point: number(coordinate,'map layer coordinate')
    if obs.get('connected') is not True or obs.get('current_action') is not None or obs.get('unreconciled') is True:
        raise ValueError('need a connected, reconciled, stationary robot observation with no active action')
    motion = obs.get('state', {}).get('motion', {})
    if isinstance(motion, dict) and (motion.get('active') or motion.get('settled') is False or motion.get('timeout') or motion.get('refresh_errors') or motion.get('status') in ('running','stopping')):
        raise ValueError('robot motion has not settled')
    generated = epoch(obs.get('generated_at'))
    readings = obs.get('readings', {})
    for key in ('position', 'state'):
        reading = readings.get(key, {})
        received = epoch(reading.get('received_at'))
        if reading.get('fresh') is not True or not 0 <= generated - received <= 30:
            raise ValueError(f'need a fresh {key} reading at snapshot time (within 30 seconds)')
    if readings['state'].get('value') in ('docked','charging'):
        raise ValueError('docked robot pose validity is not exposed by this gateway; use an already stationary undocked capture')
    if readings['state'].get('value') not in ('idle','paused'):
        raise ValueError('robot is not in a stationary-compatible state')
    captured = epoch(capture.get('captured_at'))
    received = epoch(readings['position']['received_at'])
    associated_times = [captured,received,generated,epoch(readings['state']['received_at'])]
    if max(associated_times) > time.time()+5:
        raise ValueError('capture/snapshot timestamps must not be in the future')
    if capture.get('stationary_confirmed') is not True:
        raise ValueError('confirm the robot stayed stationary during capture and pose observation')
    interval = capture.get('stationary_interval')
    if interval is None and capture.get('stationary_from') and capture.get('stationary_until'):
        interval = [capture['stationary_from'],capture['stationary_until']]
    if interval is not None:
        if not isinstance(interval, list) or len(interval) != 2:
            raise ValueError('stationary interval needs start and end timestamps')
        start,end = map(epoch,interval)
        if not start <= min(associated_times) <= max(associated_times) <= end:
            raise ValueError('confirmed stationary interval must include photo and pose times')
    elif max(associated_times)-min(associated_times) > 5:
        raise ValueError('photo and pose are over 5 seconds apart; confirm the full stationary interval')
    heading = snapshot.get('heading', {})
    if heading.get('convention') != 'math_ccw_degrees' or not heading.get('provenance'):
        raise ValueError('snapshot needs heading convention math_ccw_degrees and its provenance')
    position = readings['position'].get('value', {})
    x,y,a = [number(position.get(k), f'position.{k}') for k in ('x','y','a')]
    yaw = math.radians(a); c,s = math.cos(yaw),math.sin(yaw)
    transform = [[c,-s,0,x],[s,c,0,y],[0,0,1,0],[0,0,0,1]]
    return {'T_map_robot': transform, 'map_context': context,
            'provenance': {'instance_id': obs.get('instance_id'), 'connection_generation': obs.get('connection_generation'),
                           'sequence': obs.get('sequence'), 'generated_at': generated, 'position': readings['position'],
                           'state': readings['state'], 'capture': capture, 'heading': heading}}


def validate_gateway(url):
    parts = urlsplit(url)
    if (parts.scheme != 'http' or parts.hostname not in ('127.0.0.1','localhost','::1') or parts.username
            or parts.password or parts.path not in ('','/') or parts.query or parts.fragment):
        raise ValueError('gateway must be a fixed HTTP loopback origin, e.g. http://127.0.0.1:8000')
    try:
        if parts.port is not None and not 1 <= parts.port <= 65535:
            raise ValueError('invalid gateway port')
    except ValueError as exc:
        raise ValueError('invalid gateway port') from exc
    return url.rstrip('/')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('gateway redirects are disabled')


def read_json_url(url):
    with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=3) as response:
        data = response.read(MAX_FETCH+1)
    if len(data) > MAX_FETCH:
        raise ValueError('gateway response exceeds 8 MiB')
    return json.loads(data)


def read_snapshot(gateway):
    base = validate_gateway(gateway)
    observation = read_json_url(base+'/api/observation')
    scene = read_json_url(base+'/api/map')
    return {'scene': scene, 'observation': observation,
            'heading': {'convention': 'math_ccw_degrees',
                        'provenance': 'repository web/app.js and simulated.py convention; physical heading/origin unverified'}}


def image_dimensions(raw):
    if raw.startswith(b'\x89PNG\r\n\x1a\n') and len(raw) >= 24:
        offset = 8
        while offset+12 <= len(raw):
            length = int.from_bytes(raw[offset:offset+4],'big')
            if offset+12+length > len(raw): raise ValueError('invalid PNG chunks')
            if raw[offset+4:offset+8] == b'eXIf':
                raise ValueError('PNG EXIF orientation is not supported; export an upright metadata-free PNG matching the camera profile')
            offset += length+12
        return struct.unpack('>II',raw[16:24])
    if raw.startswith(b'\xff\xd8'):
        offset = 2; size = None
        while offset+4 <= len(raw):
            if raw[offset] != 255:
                break
            marker = raw[offset+1]; offset += 2
            if marker == 0xDA:
                break
            if marker in (0xD8,0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            length = int.from_bytes(raw[offset:offset+2], 'big')
            if length < 2 or offset+length > len(raw):
                raise ValueError('invalid JPEG segments')
            payload = raw[offset+2:offset+length]
            if marker == 0xE1 and payload.startswith(b'Exif\0\0'):
                raise ValueError('JPEG EXIF orientation is not supported; export an upright PNG without resizing/cropping and use its matching profile')
            if marker in (0xC0,0xC1,0xC2) and len(payload) >= 5:
                height,width = struct.unpack('>HH',payload[1:5]); size = (width,height)
            offset += length
        if size:
            return size
    raise ValueError('use a PNG or JPEG image (EXIF-free, original calibrated orientation)')


def decode_image(encoded):
    if not isinstance(encoded, str) or len(encoded) > MAX_BODY:
        raise ValueError('image must be bounded base64 PNG/JPEG')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError,binascii.Error) as exc:
        raise ValueError('invalid base64 image') from exc
    width,height = image_dimensions(raw)
    if not 0 < width <= 10000 or not 0 < height <= 10000 or width*height > MAX_PIXELS:
        raise ValueError('image exceeds 16 megapixels or 10000 pixels per side')
    image = cv2.imdecode(np.frombuffer(raw,np.uint8),cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if image is None or image.shape[:2] != (height,width):
        raise ValueError('image could not be decoded at declared dimensions')
    return image, {'sha256': hashlib.sha256(raw).hexdigest(), 'width':width,'height':height}


def demo_payload():
    fixture = g.synthetic_scene()
    transform = np.asarray(fixture['T_map_robot']); a = math.degrees(math.atan2(transform[1,0], transform[0,0]))
    now = time.time(); context = {'mid':'synthetic-demo','frame_id':'synthetic-floor-mm','revision':{'scene':1}}
    scene = {**context, 'units':'mm','angle_deg':0,
             'bounds': {'min_x':-2500,'min_y':-2500,'max_x':4000,'max_y':4000},
             'layers': {'outline':[{'points':[[-2500,-2500],[4000,-2500],[4000,4000],[-2500,4000]]}]}}
    obs = {'instance_id':'synthetic-demo','connection_generation':0,'sequence':1,'generated_at':now,'connected':True,
           'map':context,'current_action':None,'unreconciled':False,'state':{},
           'readings': {'position': {'value': {'x':float(transform[0,3]),'y':float(transform[1,3]),'a':a},'fresh':True,'received_at':now,'source':'synthetic fixture'},
                        'state': {'value':'idle','fresh':True,'received_at':now,'source':'synthetic fixture'}}}
    ok,encoded = cv2.imencode('.png',fixture['image'])
    if not ok: raise ValueError('could not encode demo')
    return {'label':'Synthetic demo','image':base64.b64encode(encoded).decode(),'camera':fixture['camera'],'reference':fixture['reference'],
            'snapshot':{'scene':scene,'observation':obs,'heading':{'convention':'math_ccw_degrees','provenance':'synthetic fixture'}},
            'capture':{'captured_at':now,'stationary_confirmed':True},
            'demo_polygon_pixels':fixture['pixels'], 'demo_expected_floor_mm':fixture['expected_floor']}


def process(data, zone=False):
    if not isinstance(data,dict): raise ValueError('JSON body must be an object')
    image,source = decode_image(data.get('image'))
    camera = g.validate_camera(data.get('camera'), (source['width'],source['height']))
    reference = g.validate_reference(data.get('reference'))
    adapted = adapt_snapshot(data.get('snapshot'),data.get('capture'))
    alignment = g.detect_alignment(image,camera,reference,adapted['T_map_robot'])
    alignment['physical_accuracy'] = 'unmeasured'
    result = {'alignment': alignment,'image':source,'map_context':adapted['map_context']}
    if zone:
        pixels = data.get('polygon_pixels')
        g.polygon_geometry(pixels)
        points = g.project_floor(pixels,camera,alignment['T_map_camera'])
        shape = g.polygon_geometry(points)
        result.update(schema_version=1,status='draft',units='mm', polygon_mm=shape['polygon_mm'],
                      proposed_envelope_mm=shape['envelope_mm'],
                      areas_mm2={'polygon':shape['polygon_area_mm2'],'envelope':shape['envelope_area_mm2'],'extra':shape['extra_area_mm2']},
                      polygon_pixels=pixels, uncertainty_margin_mm=0,
                      camera_profile={'id':camera['id'],'provenance':camera['provenance'],'sha256':hashlib.sha256(json.dumps(data['camera'],sort_keys=True).encode()).hexdigest()},
                      reference_profile={'id':reference['id'],'provenance':reference['provenance'],'sha256':hashlib.sha256(json.dumps(data['reference'],sort_keys=True).encode()).hexdigest()},
                      observation=adapted['provenance'],
                      execution={'supported':False,'reason':'No typed arbitrary-zone action in current gateway; geometric containment is not measured cleaning coverage'},
                      reuse='Only in the recorded map identity/frame/revision; re-align when context changes')
    return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def respond(self, status, value, content_type='application/json'):
        raw = json.dumps(value, allow_nan=False).encode() if content_type == 'application/json' else value
        self.send_response(status); self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(raw))); self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; connect-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers(); self.wfile.write(raw)

    def local_request(self):
        authority = f'127.0.0.1:{self.server.server_port}'
        if self.headers.get('Host') != authority:
            self.respond(403,{'error':'use the printed 127.0.0.1 loopback URL'}); return False
        origin = self.headers.get('Origin')
        if origin and origin != 'http://'+authority:
            self.respond(403,{'error':'cross-origin requests are disabled'}); return False
        return True

    def do_GET(self):
        if not self.local_request(): return
        assets = {'/':(ROOT/'prototype.html','text/html; charset=utf-8'), '/prototype.js':(ROOT/'prototype.js','text/javascript'), '/viewport.js':(ROOT.parent.parent/'web'/'viewport.js','text/javascript')}
        try:
            if self.path in assets:
                path,kind = assets[self.path]; self.respond(200,path.read_bytes(),kind)
            elif self.path == '/api/demo': self.respond(200,demo_payload())
            elif self.path == '/api/snapshot':
                if not self.server.gateway: raise ValueError('no gateway configured; use demo or import a matched snapshot')
                self.respond(200,read_snapshot(self.server.gateway))
            else: self.respond(404,{'error':'unknown prototype asset'})
        except (ValueError,OSError,KeyError,TypeError) as exc:
            self.respond(400,{'error':str(exc)})

    def do_POST(self):
        if not self.local_request(): return
        if self.path not in ('/api/align','/api/zone'):
            self.respond(404,{'error':'unknown prototype operation'}); return
        try:
            length = int(self.headers.get('Content-Length','0'))
            if length <= 0 or length > MAX_BODY:
                self.respond(413,{'error':'JSON body must be nonempty and at most 24 MiB'}); return
            if self.headers.get('Content-Type','').split(';')[0] != 'application/json':
                raise ValueError('Content-Type must be application/json')
            data = json.loads(self.rfile.read(length), parse_constant=lambda value: (_ for _ in ()).throw(ValueError('nonfinite JSON number')))
            self.respond(200,process(data,zone=self.path == '/api/zone'))
        except (ValueError,KeyError,TypeError,cv2.error,OverflowError,AttributeError) as exc:
            self.respond(400,{'error':str(exc)})


def make_server(port, gateway=None):
    server = ThreadingHTTPServer(('127.0.0.1',port), Handler)
    server.gateway = validate_gateway(gateway) if gateway else None
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__); commands = parser.add_subparsers(dest='command',required=True)
    serve = commands.add_parser('serve'); serve.add_argument('--port',type=int,default=8766); serve.add_argument('--gateway')
    demo = commands.add_parser('demo'); demo.add_argument('--output',type=Path,default=Path('experiments/photo-zone-runs/prototype-demo'))
    marker = commands.add_parser('marker'); marker.add_argument('--output',type=Path,required=True)
    board = commands.add_parser('board'); board.add_argument('--output',type=Path,required=True); board.add_argument('--square-mm',type=float,default=25)
    calibrate = commands.add_parser('calibrate'); calibrate.add_argument('--photos',nargs='+',type=Path,required=True); calibrate.add_argument('--square-mm',type=float,required=True); calibrate.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    if args.command in ('board','marker','calibrate'):
        if args.output.exists(): raise ValueError('output already exists; choose a new path')
        args.output.parent.mkdir(parents=True,exist_ok=True)
    if args.command == 'serve':
        server = make_server(args.port,args.gateway)
        print(f'Photo Zone Lab: http://127.0.0.1:{server.server_port} (no robot actions)',flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
        finally: server.server_close()
    elif args.command == 'demo':
        data = demo_payload(); args.output.mkdir(parents=True,exist_ok=True)
        (args.output/'photo.png').write_bytes(base64.b64decode(data['image']))
        for key in ('camera','reference','snapshot','capture'):
            (args.output/f'{key}.json').write_text(json.dumps(data[key],indent=2)+'\n')
        record = process({**data,'polygon_pixels':data['demo_polygon_pixels']},zone=True)
        (args.output/'zone.json').write_text(json.dumps(record,indent=2)+'\n')
        print(f'Synthetic demo passed through detection/projection: {args.output.resolve()}')
    elif args.command == 'marker':
        dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)
        image = cv2.copyMakeBorder(cv2.aruco.generateImageMarker(dictionary,0,800),100,100,100,100,cv2.BORDER_CONSTANT,value=255)
        if not cv2.imwrite(str(args.output), image): raise ValueError('could not write marker')
        print('Print with white border; measure the black square side in mm. Marker ID 0.')
    elif args.command == 'board':
        number(args.square_mm,'square size')
        if args.square_mm <= 0: raise ValueError('square size must be positive')
        image = g.checkerboard()
        if not cv2.imwrite(str(args.output),image): raise ValueError('could not write board')
        print(f'9 x 6 inner corners. Print so each square measures {args.square_mm:g} mm; verify actual print scale.')
    else:
        images = [decode_image(base64.b64encode(path.read_bytes()).decode())[0] for path in args.photos]
        profile = g.calibrate_camera(images,args.square_mm)
        args.output.write_text(json.dumps(profile,indent=2)+'\n'); print(args.output)

if __name__ == '__main__': main()
