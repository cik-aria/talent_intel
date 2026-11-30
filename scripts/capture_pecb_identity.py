"""Capture the pinned PECB public redirect chain; no API keys or PocketBase writes."""
import json,sys
from pathlib import Path
from datetime import datetime,timezone
import requests
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from talent_ingest.artifacts import save_snapshot
from talent_ingest.legal_adapters import PECB_URL,PECB_FINAL,pecb_identity

def main():
 root=Path(__file__).resolve().parents[1]/'var/directory_sources'
 session=requests.Session();session.trust_env=False
 redirect=session.get(PECB_URL,timeout=25,allow_redirects=False)
 if redirect.status_code!=301 or redirect.headers.get('Location')!=PECB_FINAL:raise ValueError('PECB redirect changed; source review required')
 response=session.get(PECB_FINAL,timeout=25,allow_redirects=False)
 if response.status_code!=200 or 'text/html' not in response.headers.get('Content-Type',''):raise ValueError('PECB target did not return HTML200')
 content=json.dumps({'request_url':PECB_URL,'final_url':response.url,'status':response.status_code,
  'redirects':[{'url':redirect.url,'status':redirect.status_code,'location':redirect.headers['Location']}],'html':response.text},ensure_ascii=False)
 pecb_identity({'url':PECB_URL,'purpose':'company_identity','authority_class':'primary','adapter_version':'pecb-legal:v1'},{},content)
 stamp=datetime.now(timezone.utc).isoformat()
 manifest=save_snapshot(root,company='PKNS',org_id='ORG00816',website='https://www.pkns.gov.my',pages=[{'url':PECB_URL,'content':content,'fetched_at':stamp}],failures=[])
 (root/'pecb-identity-capture.json').write_text(json.dumps({'manifest':str(manifest),'url':PECB_URL,'fetched_at':stamp}),encoding='utf-8')
 print('PECB redirect envelope captured and validated; no database writes.')

if __name__=='__main__':main()
