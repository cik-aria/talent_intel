"""Small Camofox REST adapter for rendered Bursa pages and browser PDF downloads."""
import base64
from contextlib import contextmanager
from datetime import date
import json
import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from .bursa import (DISCLOSURE_HOST, MAX_PDF_BYTES, SEARCH_URL, company_matches,
                    official_url, parse_search, validate_query)

SEARCH_JS = """(() => {
  const table = document.querySelector('#table-announcements');
  const info = document.querySelector('#table-announcements_info');
  const next = document.querySelector('#table-announcements_next');
  const loading = table && /Loading\\.\\.\\./.test(table.textContent);
  return {url:location.href, draw:window.__talentBursaDraw||0, ready:!!(table && info && !loading && info.textContent),
    html:(table?.outerHTML||'')+(info?.outerHTML||'')+(next?.outerHTML||'')};
})()"""


class CamofoxError(RuntimeError):
    def __init__(self,status,message):
        self.status=status
        super().__init__(f'Camofox HTTP {status}: {message}')


class CamofoxBrowser:
    def __init__(self, base_url=None, wait_seconds=30, session=None):
        self.base_url = (base_url or os.getenv('CAMOFOX_BASE_URL') or 'http://localhost:9377').rstrip('/')
        p = urlsplit(self.base_url)
        if (p.username or p.password or p.query or p.fragment or p.path or
                (p.scheme != 'https' and not (p.scheme == 'http' and p.hostname in ('localhost','127.0.0.1','::1')))):
            raise ValueError('Camofox URL must be local HTTP or HTTPS without embedded credentials')
        self.user_id = 'talent-bursa-' + uuid4().hex
        self.wait_seconds = wait_seconds
        self.session = session or requests.Session()
        if os.getenv('CAMOFOX_API_KEY'):
            self.session.headers['Authorization'] = 'Bearer ' + os.environ['CAMOFOX_API_KEY']

    def request(self, method, path, **body):
        if method in ('GET','DELETE'):
            kwargs = {'params':{'userId':self.user_id, **body}}
        else:
            kwargs = {'json':{'userId':self.user_id, **body}}
        r = self.session.request(method, self.base_url+path, timeout=(10,90), **kwargs)
        if not r.ok:
            try: detail=str(r.json().get('error','operation failed'))[:200]
            except ValueError: detail='operation failed'
            raise CamofoxError(r.status_code,detail)
        data = r.json()
        if data.get('error') or data.get('ok') is False:
            raise RuntimeError('Camofox operation failed: '+str(data.get('error','unknown error'))[:200])
        return data

    @contextmanager
    def tab(self, url=None):
        if url: official_url(url)
        opened = self.request('POST','/tabs',sessionKey=self.user_id, **({'url':url} if url else {}))
        tab_id = opened['tabId']
        try:
            yield tab_id
        finally:
            self.request('DELETE','/tabs/'+tab_id)

    def evaluate(self, tab, expression):
        return self.request('POST',f'/tabs/{tab}/evaluate',expression=expression)['result']

    def wait(self, tab, expression, previous=None, draw=None):
        deadline = time.monotonic()+self.wait_seconds
        while time.monotonic() < deadline:
            try: data = self.evaluate(tab, expression)
            except CamofoxError as exc:
                if exc.status not in (409,429,502,503): raise
                time.sleep(min(.5,max(0,deadline-time.monotonic())))
                continue
            if data.get('ready') and (draw is None or data.get('draw',0) >= draw) and (previous is None or data.get('html') != previous):
                official_url(data['url'])
                return data
            time.sleep(min(.5, max(0,deadline-time.monotonic())))
        raise TimeoutError('Bursa page did not finish rendering; capture held')

    def page(self, url, marker):
        with self.tab(url) as tab:
            expression = """(() => {
              const root=document.querySelector(MARKER);
              const copy=document.body?.cloneNode(true);
              copy?.querySelectorAll('script,style,noscript').forEach(x=>x.remove());
              return {url:location.href,ready:!!root,html:copy?.innerHTML||''};
            })()""".replace('MARKER',json.dumps(marker))
            return self.wait(tab,expression)

    def search(self, company, start, end, category, max_pages):
        validate_query(company,start,end,max_pages)
        if category not in ('CI,COCI','AR,ARCO'): raise ValueError('unsupported Bursa search category')
        rows, pages, failures = [], [], []
        with self.tab(SEARCH_URL) as tab:
            self.wait(tab,SEARCH_JS)
            params = {'inCompany':company['stock_code'], 'inMarket':category, 'inTopStock':'',
                      'inDate':date.fromisoformat(start).strftime('%d/%m/%Y'),
                      'inDateTo':date.fromisoformat(end).strftime('%d/%m/%Y')}
            expression = """(() => {
              const values=VALUES;
              for (const [id,value] of Object.entries(values)) {
                const el=document.getElementById(id); if(!el) throw Error('Bursa filter missing: '+id);
                if(el.tagName==='SELECT' && !Array.from(el.querySelectorAll('option')).some(o=>o.value===value))
                  throw Error('Bursa filter option missing: '+id);
                el.value=value; el.dispatchEvent(new Event('change',{bubbles:true}));
              }
              const label=document.querySelector('#inCompany').selectedOptions[0].textContent;
              window.__talentBursaDraw=0;
              window.__talentBursaObserver?.disconnect();
              const table=document.querySelector('#table-announcements');
              // Observe actual row replacement; jQuery is not a public page global.
              // One callback runs after the synchronous table redraw finishes.
              window.__talentBursaObserver=new MutationObserver(()=>{
                if(!/Loading\\.\\.\\./.test(table.textContent) && table.querySelector('tbody tr'))
                  window.__talentBursaDraw++;
              });
              window.__talentBursaObserver.observe(table.querySelector('tbody'),{childList:true,subtree:true});
              document.querySelector('.form-submit-btn').click();
              return {company_label:label};
            })()""".replace('VALUES',json.dumps(params))
            selected = ' '.join(self.evaluate(tab,expression)['company_label'].split())
            # Bursa appends the exact stock code to the legal/display company name.
            suffix = ' ('+company['stock_code']+')'
            label = selected[:-len(suffix)] if selected.endswith(suffix) else selected
            if not company_matches(label,company): raise ValueError('Bursa company option does not match registry')
            previous = None
            total = None
            seen = set()
            for page_number in range(max_pages):
                try:
                    snapshot = self.wait(tab,SEARCH_JS,previous,draw=page_number+1)
                    pages.append(snapshot['html'])
                    result = parse_search(snapshot['html'],company,start,end)
                    if total is not None and result['total'] != total:
                        raise ValueError('search changed during pagination; retry bounded window')
                    total = result['total']
                    if result['first'] != (len(rows)+1 if total else 0): raise ValueError('search page gap/repeat')
                    if any(r['announcement_id'] in seen for r in result['rows']): raise ValueError('duplicate filing across pages')
                    seen.update(r['announcement_id'] for r in result['rows'])
                    rows.extend(result['rows'])
                    if result['last'] == total: break
                    if page_number+1 == max_pages:
                        failures.append('page_limit_reached'); break
                    previous = snapshot['html']
                    self.request('POST',f'/tabs/{tab}/click',selector='#table-announcements_next:not(.disabled)')
                except Exception as exc:
                    failures.append(str(exc)[:300]); break
        return rows,pages,failures

    def pdf(self, url):
        official_url(url,DISCLOSURE_HOST)
        with self.tab() as tab:
            # Attachment navigation may abort because Firefox started a download.
            # Accept that only if a matching, complete PDF download actually exists.
            try: self.request('POST',f'/tabs/{tab}/navigate',url=url)
            except RuntimeError: pass
            downloads = self.request('GET',f'/tabs/{tab}/downloads',includeData='true',maxBytes=MAX_PDF_BYTES)['downloads']
            if not downloads:
                self.request('POST',f'/tabs/{tab}/fetch-current-resource')
                downloads = self.request('GET',f'/tabs/{tab}/downloads',includeData='true',maxBytes=MAX_PDF_BYTES)['downloads']
            matches = [d for d in downloads if d.get('url') == url and not d.get('failure')]
            if len(matches) != 1 or not matches[0].get('dataBase64'):
                raise ValueError('missing, wrong or oversized browser PDF download')
            raw = base64.b64decode(matches[0]['dataBase64'],validate=True)
            if not raw.startswith(b'%PDF-') or len(raw)>MAX_PDF_BYTES:
                raise ValueError('browser attachment is not a valid bounded PDF')
            return raw
