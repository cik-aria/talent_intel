"""Serve the UI against an explicitly configured disposable PocketBase instance."""
import argparse,os,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from talent_ingest.relational_schema import SandboxClient
from talent_ingest.ui_server import create_server

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--pb-url',required=True);p.add_argument('--port',type=int,default=8770)
    p.add_argument('--cache-root',default='var/ui_cache');p.add_argument('--jobs-root')
    a=p.parse_args();token=os.environ.get('TALENT_PB_TOKEN')
    if not token:p.error('TALENT_PB_TOKEN is required; never put a token on the command line')
    server=create_server(SandboxClient(a.pb_url,token),a.cache_root,port=a.port,jobs_root=a.jobs_root)
    print('Local S12 host: http://127.0.0.1:'+str(server.server_port),flush=True)
    try:server.serve_forever()
    finally:server.server_close()
if __name__=='__main__':main()
