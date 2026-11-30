"""Serve private UI projections on loopback using a disposable PocketBase database."""
import json
import mimetypes
import threading
import time
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,unquote
import requests
from .relational_schema import require_loopback
from .ui_projection import acquire_ui_snapshot,build_ui_projection
from .cache_generation import publish_generation,read_latest
from .update_run import audit_report

PUBLIC=Path(__file__).resolve().parents[1]/'public'

class UiApplication:
    def __init__(self,client,cache_root,*,jobs_root=None):
        require_loopback(client.url);client.assert_sandbox()
        self.client=client;self.cache_root=Path(cache_root).resolve()
        if self.cache_root.is_relative_to(PUBLIC.resolve()):raise ValueError('private cache cannot be in public')
        self.jobs_root=Path(jobs_root).resolve() if jobs_root else None
        self.lock=threading.Lock();self.cached={}
    def session(self,token):
        if not token:return None
        try:
            with requests.Session() as s:
                s.trust_env=False
                r=s.post(self.client.url+'/api/collections/users/auth-refresh',headers={'Authorization':'Bearer '+token},timeout=5,allow_redirects=False)
            if r.status_code!=200:return None
            record=r.json().get('record',{})
            if not record.get('id') or record.get('role') not in ('user','admin'):return None
            return {'account_id':record['id'],'role':record['role']}
        except (requests.RequestException,ValueError):return None
    def projection(self,session):
        role=session['role']
        with self.lock:
            # Bounded private cache. Current badges still age against original verification.
            now=time.monotonic();prior=self.cached.get(role)
            if prior and now-prior[0]<30:return {**prior[1],'account_id':session['account_id']}
            self.client.assert_sandbox()
            runs=None
            if role=='admin' and self.jobs_root is not None:
                runs=[]
                for path in sorted(self.jobs_root.glob('update/*/run.json')):
                    if not path.resolve().is_relative_to(self.jobs_root):raise ValueError('checkpoint escapes configured root')
                    report=audit_report(self.jobs_root,path.parent.name)
                    if report is not None:runs.append(report)
            data=build_ui_projection(acquire_ui_snapshot(self.client),now=datetime.now(timezone.utc),operator=role=='admin',run_reports=runs)
            root=self.cache_root/role
            manifest=publish_generation(root,baseline_fingerprint=data['baseline_fingerprint'],datasets={'ui':data})
            # Read the verified report cache manifest/files; expose only the fully published envelope.
            loaded=read_latest(root,expected_baseline=data['baseline_fingerprint'])
            result={**loaded['datasets']['ui'],'generation_id':manifest['generation_id']}
            self.cached[role]=(now,result)
            return {**result,'account_id':session['account_id']}
    def edit(self,token,body):
        self.client.assert_sandbox()
        with requests.Session() as s:
            s.trust_env=False
            r=s.post(self.client.url+'/api/talent/v2/manual-edit',json=body,headers={'Authorization':'Bearer '+token},timeout=30,allow_redirects=False)
        if r.status_code==200:
            with self.lock:self.cached.clear()
        return r.status_code,r.content

def create_server(client,cache_root,*,port=0,jobs_root=None,app_class=UiApplication):
    app=app_class(client,cache_root,jobs_root=jobs_root)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def handle(self):
            try:super().handle()
            except (ConnectionResetError,BrokenPipeError):pass
        def send(self,code,body,kind='application/json'):
            if not isinstance(body,bytes):body=json.dumps(body).encode()
            self.send_response(code);self.send_header('Content-Type',kind)
            self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(body)
        def valid_host(self):
            return self.headers.get('Host') in ('127.0.0.1:'+str(self.server.server_port),'localhost:'+str(self.server.server_port))
        def identity(self):
            header=self.headers.get('Authorization','')
            token=header[7:] if header.startswith('Bearer ') else ''
            return token,app.session(token)
        def do_GET(self):
            if not self.valid_host():return self.send(403,{'error':'invalid_host'})
            path=urlsplit(self.path).path
            if path.startswith('/api/'):
                if path not in ('/api/ui/v1/session','/api/ui/v1/projection'):return self.send(404,{'error':'not_found'})
                token,session=self.identity()
                if session is None:return self.send(401,{'error':'unauthenticated'})
                if path.endswith('/session'):return self.send(200,session)
                try:return self.send(200,app.projection(session))
                except Exception:return self.send(503,{'error':'projection_unavailable'})
            if path=='/ui-config.js':return self.send(200,('window.TALENT_PB_URL='+json.dumps(client.url)+';').encode(),'text/javascript')
            if path=='/':path='/index.html'
            target=(PUBLIC/unquote(path).lstrip('/')).resolve()
            if not target.is_relative_to(PUBLIC.resolve()) or not target.is_file() or target.suffix not in ('.html','.js','.css','.svg','.png','.ico','.woff2'):
                return self.send(404,{'error':'not_found'})
            return self.send(200,target.read_bytes(),'text/javascript' if target.suffix=='.js' else mimetypes.guess_type(target)[0] or 'application/octet-stream')
        def do_POST(self):
            if not self.valid_host():return self.send(403,{'error':'invalid_host'})
            if urlsplit(self.path).path!='/api/ui/v1/manual-edit':return self.send(404,{'error':'not_found'})
            token,session=self.identity()
            if session is None:return self.send(401,{'error':'unauthenticated'})
            if session['role']!='admin':return self.send(403,{'error':'forbidden'})
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=20000:return self.send(400,{'error':'invalid_request'})
                body=json.loads(self.rfile.read(length))
            except (ValueError,TypeError):return self.send(400,{'error':'invalid_request'})
            try:code,result=app.edit(token,body)
            except requests.RequestException:return self.send(503,{'error':'outcome_unknown_retry_exact_key'})
            return self.send(code,result)
    server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
    server.application=app
    return server
