"""Narrow primary directory adapters. Missing identity/date facts stay missing."""
from html.parser import HTMLParser
from html import unescape
from talent_ingest.artifacts import validate_url
import re

PKNS_URL='https://www.pkns.gov.my/en/subsidiaries/'

class _Page(HTMLParser):
    def __init__(self,content):
        super().__init__(convert_charrefs=True)
        self.content=content;self.lines=[0]
        for match in re.finditer('\n',content):self.lines.append(match.end())
        self.headings=[];self.current=None;self.canonicals=[];self.footers=[];self.footer_ends=[]
        self.ignored=[];self.links=[];self.anchor=None;self.visible_tail="";self.visibility=[];self.hidden_headings=[]
    def position(self):
        line,column=self.getpos();return self.lines[line-1]+column
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        hidden=any(h for _,h in self.visibility) or 'hidden' in attrs or attrs.get('aria-hidden','').lower()=='true' or bool(re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)',attrs.get('style',''),re.I))
        if tag not in ('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'):self.visibility.append((tag,hidden))
        if hidden:
            if tag in ('h1','h2','h3','h4','h5','h6'):self.hidden_headings.append({'tag':tag,'start':self.position()})
            if tag=='a' and re.search(r'Website:\s*$',self.visible_tail,re.I):self.visible_tail=''
            return
        if tag in ('script','style','template','noscript','nav'):self.ignored.append(tag)
        if self.ignored:return
        if tag=='link' and 'canonical' in attrs.get('rel','').split():self.canonicals.append(attrs.get('href'))
        if tag=='footer':self.footers.append(self.position())
        if tag=='a' and re.search(r'Website:\s*$',self.visible_tail,re.I):
            self.anchor={'url':attrs.get('href',''),'start':self.position()}
        if tag in ('h1','h2','h3','h4','h5','h6'):
            if self.current is not None:raise ValueError('nested directory headings')
            self.current={'tag':tag,'start':self.position(),'text':[],'classes':attrs.get('class','').split()}
    def handle_endtag(self,tag):
        hidden=any(h for _,h in self.visibility)
        match=next((i for i in range(len(self.visibility)-1,-1,-1) if self.visibility[i][0]==tag),None)
        if match is not None:self.visibility=self.visibility[:match]
        if hidden:return
        if self.ignored:
            if tag==self.ignored[-1]:self.ignored.pop()
            return
        if tag=='a' and self.anchor:
            self.anchor['end']=self.content.index('>',self.position())+1;self.links.append(self.anchor);self.anchor=None;self.visible_tail=''
        if tag=='footer':self.footer_ends.append(self.position())
        if self.current and tag==self.current['tag']:
            row=self.current;row['end']=self.content.index('>',self.position())+1
            row['text']=' '.join(''.join(row['text']).split());self.headings.append(row);self.current=None
    def handle_data(self,data):
        if not self.ignored and not any(h for _,h in self.visibility):
            self.visible_tail=(self.visible_tail+data)[-200:]
            if self.current:self.current['text'].append(data)


def pkns_subsidiaries(endpoint,source,content):
    """Certify only named entries in PKNS's subsidiaries section, not national coverage."""
    expected={'url':PKNS_URL,'purpose':'cohort_list','authority_class':'primary','discovery_scope':'state_glc','adapter_version':'pkns-subsidiaries:v1'}
    if any(endpoint.get(k)!=v for k,v in expected.items()):raise ValueError('PKNS source scope mismatch')
    page=_Page(content);page.feed(content);page.close()
    if page.current or page.ignored or page.canonicals!=[PKNS_URL] or len(page.footers)!=1 or len(page.footer_ends)!=1 or page.footer_ends[0]<=page.footers[0]:raise ValueError('incomplete or wrong PKNS document')
    titles=[h for h in page.headings if h['tag']=='h3']
    sections=[h for h in page.headings if h['tag']=='h4' and h['text']=='Group of Companies']
    if len(titles)!=1 or titles[0]['text']!='Subsidiaries' or len(sections)!=1:raise ValueError('PKNS section changed')
    start=sections[0]['end'];end=page.footers[0]
    if not titles[0]['start']<start<end:raise ValueError('PKNS section order changed')
    headings=[h for h in page.headings if start<=h['start']<end]
    if any(start<=h['start']<end for h in page.hidden_headings) or any(h['tag'] not in ('h5','h6') for h in headings):raise ValueError('PKNS company layout changed')
    rows=[]
    companies=[h for h in headings if h['tag']=='h5']
    for index,heading in enumerate(companies):
        name=heading['text']
        if 'elementor-heading-title' not in heading['classes'] or not re.fullmatch(r"[A-Z0-9 &.,'()/–-]+(?:BERHAD|BHD)",name):raise ValueError('unsupported PKNS company heading')
        boundary=companies[index+1]['start'] if index+1<len(companies) else end
        links=[link for link in page.links if heading['end']<=link['start']<link['end']<=boundary]
        if len(links)>1:raise ValueError('ambiguous PKNS company website')
        identity_link=None
        if links:
            link=links[0];url=link['url'];validate_url(url)
            a,b=link['start'],link['end']
            identity_link={'url':url,'quote':content[a:b],'quote_start':a,'quote_end':b}
        quote=content[heading['start']:heading['end']]
        rows.append({'name_raw':name,'registration_number':'','jurisdiction':'','group_key':'state_glc','context_relationship':'subsidiary',
            'status':'verified','effective_at':'','website':'','identity_link':identity_link,'quote':quote,'quote_start':heading['start'],'quote_end':heading['end']})
    if not rows:raise ValueError('empty PKNS directory; never infer exits')
    # No dated completeness statement, incorporation IDs, or entry dates on this page.
    return {'rows':rows,'complete':False}


# Trusted source semantics are available for read-only recovery even after capture expiry.
pkns_subsidiaries.context_relationship='subsidiary'

def certified_adapters():
    from talent_ingest.mof_directory import mof_departments
    return {'pkns-subsidiaries:v1':pkns_subsidiaries,'mof-departments:v1':mof_departments}
