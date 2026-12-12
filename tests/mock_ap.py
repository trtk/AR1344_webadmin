"""Fake Kaon AR1344E web API for tests and UI development – NOT a real device.

Usage: MOCK_MASTER=1 python3 mock_ap.py <port>      (login admin / secret)
Implements: auth/token, wlans/<r>/guests/<s>[/clients], wlans/<r>/clients, wireless,
mesh (friendly/mode), device, schedule/guest, device/info/arptable, operation/reboot,
mesh/topology (master only; MOCK_PEERS=ip:port,... lists the slaves, the first one wired, the others wireless).
Set MOCK_SYNC=1 on slaves to copy the master's settings MOCK_SYNC_DELAY s (default 12) after a change
(via the MOCK_SHARED file). MOCK_GROUP_SECS (default 0): after a change on the master, every AP refuses
writes for that long with HTTP 201 "mesh grouping", like the real firmware.
"""
import json,hashlib,base64,sys,random,os,time
MASTER=os.environ.get('MOCK_MASTER')=='1'; SYNC_DELAY=float(os.environ.get('MOCK_SYNC_DELAY','12')); GROUP_SECS=float(os.environ.get('MOCK_GROUP_SECS','0')); SHARED=os.environ.get('MOCK_SHARED','/tmp/mock_master.json')
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
USER,PW='admin','secret'
CH='abc123'; TOK='T-'+sys.argv[1]
DOWN=[0]
W={'band-steering':True,'5g':{'radio':{'id':0,'bandwidth':4,'channel':40,'sideband':1,'wmm':1,'dfs':1,'wps':0,'airtime-frame':False,'dfs_status':'ok'},'wlans':[{'id':0,'ssid_id':0,'status':True,'ssid':'Home-5G','enc-method':'WPA3 Mixed','enc-key':'mainpass123','enc-algorithm':'aes','hidden':False,'isolate':False,'wmf':False}]},'2g':{'radio':{'id':1,'bandwidth':1,'channel':1,'sideband':'0','wmm':1,'wps':0,'airtime-frame':False},'wlans':[{'id':1,'ssid_id':0,'status':True,'ssid':'Home-2.4G','enc-method':'WPA3 Mixed','enc-key':'mainpass123','enc-algorithm':'aes','hidden':False,'isolate':False,'wmf':False}]}}
LAST=[None]
G={(r,s):{"status":"disable","ssid":f"Telekom-Guest0{s}-{'5G' if r==0 else '2.4G'}","channel":"40","encryption":{"method":"WPA3 Mixed","key":"oldkey123"},"bssid":"aa","hidden":"disable","isolate":"disable","max_clients":"128","id":r,"ssid_id":s} for r in (0,1) for s in (1,2)}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def out(self,code,obj,extra=()):
        b=(json.dumps(obj) if not isinstance(obj,str) else obj).encode()
        self.send_response(code)
        for k,v in extra: self.send_header(k,v)
        self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def authed(self,cookie=False):
        ok=self.headers.get('X-Auth-Token')==TOK
        if cookie: ok=ok and 'id=7' in (self.headers.get('Cookie') or '')
        return ok
    def redirect(self): self.out(200,'<HTML><HEAD><meta http-equiv="refresh" content="0;url=http://x/login.html"></HEAD>')
    def body(self):
        n=int(self.headers.get('Content-Length') or 0); return json.loads(self.rfile.read(n) or b'{}')
    def do_GET(self):
        p=self.path.strip('/')
        if time.time()<DOWN[0]: return self.out(503,'rebooting')
        if p=='api/wireless':
            if not self.authed(True): return self.redirect()
            if not MASTER and os.environ.get('MOCK_SYNC')=='1' and os.path.exists(SHARED+'.main') and time.time()-os.path.getmtime(SHARED+'.main')>SYNC_DELAY:
                d=json.load(open(SHARED+'.main'))
                for k in ('5g','2g'): W[k]['wlans'][0].update({x:d[k]['wlans'][0][x] for x in ('ssid','enc-key','enc-method')})
            return self.out(200,W)
        if p=='api/auth/token': return self.out(200,{"auth":{"challenge":CH}})
        if p.startswith('api/wlans/') and p.endswith('/clients'): return self.out(200,{"clients":([{"mac":"AA:BB:CC:00:11:2"+p[10],"rssi":-55,"hostname":"phone-"+p[10]},{"mac":"02:3a:ef:00:00:49","rssi":-62}] if '/guests/' not in p else [])})
        if p.startswith('api/wlans/') and '/guests/' in p:
            if not self.authed(): return self.redirect()
            _,_,r,_,s=p.split('/'); k=(int(r),int(s))
            if k not in G: return self.out(400,'Invalid SSID ID')
            if not MASTER and os.environ.get('MOCK_SYNC')=='1' and os.path.exists(SHARED) and time.time()-os.path.getmtime(SHARED)>SYNC_DELAY:
                for kk,v in json.load(open(SHARED)).items(): G[tuple(map(int,kk.split(',')))].update(v)
            return self.out(200,{"wlan":G[k]})
        if p=='api/schedule/guest':
            if not self.authed(): return self.redirect()
            return self.out(200,{"schedule":{"use":0}})
        if False:
            if not self.authed(): return self.redirect()
            return self.out(200,{"clients":[{"mac":"AA:BB:CC:00:11:2"+p[10],"rssi":-55,"hostname":"phone-"+p[10]},{"mac":"02:3a:ef:00:00:49","rssi":-62}]})
        if p=='api/device/info/arptable':
            if not self.authed(True): return self.redirect()
            return self.out(200,{"arp":[{"ipaddress":"192.168.1.77","macaddress":"aa:bb:cc:00:11:20"}]})
        if p=='api/mesh/topology':
            if not self.authed(True): return self.redirect()
            if not MASTER: return self.out(200,{"out-body":[]})
            peers=[x for x in os.environ.get('MOCK_PEERS','').split(',') if x]
            nodes=[{"index":"1","parent":"0","ip":"127.0.0.1:"+sys.argv[1],"bssid2":"74:3a:ef:00:00:01","bssid5":"74:3a:ef:00:00:02","uptype":"master","name":"Living room","rssi":" "}]
            for i,peer in enumerate(peers):
                nodes.append({"index":str(i+2),"parent":"1","ip":peer,"bssid2":"74:3a:ef:00:01:%02x"%i,"bssid5":"74:3a:ef:00:02:%02x"%i,
                              "uptype":"Ethernet" if i==0 else "WWan802.11","name":"AP-"+peer.rsplit(':',1)[-1],"rssi":" " if i==0 else str(-61-17*(i-1))})
            return self.out(200,{"out-body":nodes})
        if p in('api/mesh','api/device'):
            if not self.authed(True): return self.redirect()
            return self.out(200,{"mesh":{"friendly":("Living room" if MASTER else "AP-"+sys.argv[1]),"mode":"Master" if MASTER else "Repeater","mesh-uptype":"Wireless"}} if p=='api/mesh' else {"device":{"model":"AR1344E"}})
        self.redirect()
    def do_POST(self):
        if self.path.strip('/')=='api/operation/reboot':
            if not self.authed(): return self.redirect()
            DOWN[0]=time.time()+45; return self.out(200,{"result":"ok"})
        if self.path.strip('/')=='api/auth/token':
            a=self.body()['auth']
            if base64.b64decode(a['username']).decode()==USER and a['authHash']==hashlib.md5(f"{USER}_{PW}_{CH}".encode()).hexdigest():
                return self.out(200,{"token":{"id":TOK}},[('Set-Cookie','id=7; HttpOnly'),('Set-Cookie','XSRF-TOKEN=xx')])
            return self.out(401,{"error":"bad"})
        self.out(405,'no')
    def grouping(self):
        g=SHARED+'.group'
        return GROUP_SECS>0 and os.path.exists(g) and time.time()-os.path.getmtime(g)<GROUP_SECS
    def mark_group(self):
        if MASTER and GROUP_SECS>0: open(SHARED+'.group','w').close()
    def do_PUT(self):
        p=self.path.strip('/')
        if not self.authed(): return self.redirect()
        if self.grouping():
            self.body(); return self.out(201,{"text":"System setting is not applied during the mesh grouping.\rWhen the WPS LEDs of all slaves are solid, please try again."})
        if p=='api/wireless':
            b=self.body()['in-body']; LAST[0]=b
            json.dump(b,open('/tmp/mock_last_put.json','w'),indent=1)
            for k in ('5g','2g'):
                W[k]['wlans'][0].update(b[k]['wlans'][0]); 
            if MASTER: json.dump(W,open(SHARED+'.main','w')); self.mark_group()
            return self.out(200,{"result":"ok"})
        _,_,r,_,s=p.split('/'); w=self.body()['wlan']; G[(int(r),int(s))].update(w)
        if MASTER: json.dump({f"{a},{b}":v for (a,b),v in G.items()},open(SHARED,'w')); self.mark_group()
        self.out(200,{"result":"ok"})
ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()
