"""Source-specific company-number extraction. These are publisher claims, not SSM validation."""
import json,re
from html.parser import HTMLParser

PECB_URL='https://pecb.com.my/'
PECB_FINAL='https://www.pecbproperties.com.my/'

class _LegalFooter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.depth=0;self.ignored=[];self.paragraph=None;self.paragraphs=[];self.found=0;self.visibility=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        hidden=any(h for _,h in self.visibility) or 'hidden' in attrs or attrs.get('aria-hidden','').lower()=='true' or bool(re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)',attrs.get('style',''),re.I))
        if tag not in ('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'):self.visibility.append((tag,hidden))
        if hidden:return
        if tag in ('script','style','template','noscript'):self.ignored.append(tag)
        if self.ignored:return
        if tag=='footer':
            if attrs.get('id')=='pecb-footer-final':self.found+=1;self.depth=1
            elif self.depth:self.depth+=1
        if self.depth and tag=='p':
            if self.paragraph is not None:raise ValueError('nested legal paragraph')
            self.paragraph=[]
    def handle_endtag(self,tag):
        hidden=any(h for _,h in self.visibility)
        match=next((i for i in range(len(self.visibility)-1,-1,-1) if self.visibility[i][0]==tag),None)
        if match is not None:self.visibility=self.visibility[:match]
        if hidden:return
        if self.ignored:
            if self.ignored[-1]==tag:self.ignored.pop()
            return
        if tag=='p' and self.paragraph is not None:self.paragraphs.append(''.join(self.paragraph));self.paragraph=None
        if tag=='footer' and self.depth:self.depth-=1
    def handle_data(self,data):
        if not self.ignored and not any(h for _,h in self.visibility) and self.paragraph is not None:self.paragraph.append(data)


def pecb_identity(endpoint,source,content):
    required={'url':PECB_URL,'purpose':'company_identity','authority_class':'primary','adapter_version':'pecb-legal:v1'}
    if any(endpoint.get(k)!=v for k,v in required.items()):raise ValueError('PECB identity scope mismatch')
    envelope=json.loads(content)
    if not isinstance(envelope,dict) or set(envelope)!={'request_url','final_url','status','redirects','html'}:raise ValueError('invalid HTTP capture envelope')
    if envelope['request_url']!=PECB_URL or envelope['final_url']!=PECB_FINAL or envelope['status']!=200 or envelope['redirects']!=[{'url':PECB_URL,'status':301,'location':PECB_FINAL}]:raise ValueError('unverified PECB redirect chain')
    if not isinstance(envelope['html'],str):raise ValueError('HTML required')
    footer=_LegalFooter();footer.feed(envelope['html']);footer.close()
    if footer.found!=1 or footer.depth or footer.ignored or footer.paragraph is not None:raise ValueError('incomplete legal footer')
    pattern=r'PECB Properties Berhad\. Reg ([0-9]{12}) \(([0-9]{5,8}-[A-Z])\)\. All Rights Reserved\.'
    matches=[]
    for text in footer.paragraphs:
        text=text.strip()
        if re.fullmatch(r'(?:©\s*[0-9]{4}\s+)?'+pattern,text):matches.append(re.search(pattern,text))
    if len(matches)!=1:raise ValueError('missing or conflicting company-number statement')
    quote=matches[0].group();positions=[m.start() for m in re.finditer(re.escape(quote),content)]
    if len(positions)!=1:raise ValueError('ambiguous legal quote location')
    start=positions[0]
    # MY is the versioned jurisdiction namespace for this Malaysian publisher;
    # this adapter does not claim independent registry verification.
    return {'name_raw':'PECB Properties Berhad','registration_number':matches[0][1],'jurisdiction':'MY',
            'quote':quote,'quote_start':start,'quote_end':start+len(quote)}


def certified_identity_adapters():
    from talent_ingest.fund_state_legal import certified_fund_state_identity_adapters
    return {'pecb-legal:v1':pecb_identity,**certified_fund_state_identity_adapters()}
