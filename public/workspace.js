/* Shared presentation shell. Data and authentication remain owned by each page. */
(() => {
  // Cloudflare Pages redirects .html links to extensionless routes.
  const route = location.pathname.split('/').pop() || 'index';
  const page = route.endsWith('.html') ? route : route + '.html';
  const pages = {
    'directory.html': ['Talent Directory', 'Talent Directory', 'Discover and evaluate executive talent across industries, organisations and leadership roles.'],
    'company.html': ['Company Directory', 'Company Directory', 'Browse organisations tracked across the talent database.'],
    'relationships.html': ['Relationships', 'Relationship Explorer', 'Explore executive networks, board overlaps and shared career histories.'],
    'pathways.html': ['Pathways', 'Leadership Pathways', 'Find leaders who are climbing or on the move, see how far their network reaches, and read the routes people take to the top.'],
    'succession.html': ['Succession', 'Succession Planning', 'Explore retirement exposure and potential successors across key roles.'],
    'reports.html': ['Talent Sourcing', 'Talent Sourcing', 'Compare candidates for a role and keep the paper that goes to the decision-makers.'],
    'guide.html': ['Guide', 'App Guide', 'Short narrated videos on each part of the app.']
  };
  // Pages reached from a list rather than the rail; they highlight their parent rail item.
  const children = { 'profile.html': ['directory.html', 'Profile'], 'data-status.html': ['directory.html', 'Data Status'], 'sources.html': ['directory.html', 'Sources'], 'company-profile.html': ['company.html', 'Company Profile'], 'users.html': ['directory.html', 'User Management'] };
  if (!pages[page] && !children[page]) return;
  document.body.classList.add('workspace', 'workspace-' + page.replace('.html',''));
  const railPage = children[page] ? children[page][0] : page;
  const [section,title,description] = children[page] ? [pages[railPage][0], children[page][1], ''] : pages[page];
  // Slim navy icon rail on the left; the blue header band holds the page title and actions.
  const icons = ['users', 'buildings', 'graph', 'path', 'tree-structure', 'file-text', 'question'];
  const rail = document.createElement('aside'); rail.className = 'workspace-rail'; rail.id = 'workspace-nav';
  rail.innerHTML = `<a class="workspace-rail-brand" href="directory.html" title="Talent Intelligence" aria-label="Talent Intelligence home">TI</a>
    <nav aria-label="Main navigation">${Object.entries(pages).map(([href, info], i) =>
      `<a href="${href}" title="${info[0]}" aria-label="${info[0]}" ${href === railPage ? 'aria-current="page"' : ''}><i class="ph ph-${icons[i]}" aria-hidden="true"></i><span>${info[0]}</span></a>`).join('')}</nav>`;
  document.body.prepend(rail);
  const top = document.querySelector('.topbar');
  const toggle = document.createElement('button'); toggle.className='workspace-menu'; toggle.type='button'; toggle.textContent='☰';
  toggle.setAttribute('aria-label','Toggle navigation'); toggle.setAttribute('aria-expanded','false'); toggle.setAttribute('aria-controls','workspace-nav');
  toggle.onclick=()=>{const open=document.body.classList.toggle('nav-open');toggle.setAttribute('aria-expanded',String(open));};
  const pageTitle = document.createElement('div'); pageTitle.className = 'workspace-band-title'; pageTitle.textContent = title;
  top.prepend(toggle, pageTitle);
  const talia = document.createElement('button'); talia.type = 'button'; talia.className = 'workspace-talia'; talia.id = 'talia-open';
  talia.innerHTML = '<i class="ph ph-chat-circle-text" aria-hidden="true"></i> <span></span>';
  // One Ask TALIA button per page, worded for what the page is for. The starter question is
  // pre-filled (never sent) and the user finishes it. Pages can narrow it with setTaliaContext,
  // e.g. a profile names the person once it has loaded.
  const taliaDefaults = {
    'directory.html': ['Ask TALIA to find people', 'Find executives who '],
    'company.html': ['Ask TALIA about organisations', 'Who sits on the board of '],
    'relationships.html': ['Ask TALIA about connections', 'Who are the most connected directors in '],
    'pathways.html': ['Ask TALIA about career paths', 'What career paths lead to Group CEO in '],
    'succession.html': ['Ask TALIA about succession', 'Who could succeed the CEO of '],
    'reports.html': ['Ask TALIA about candidates', 'Compare the shortlisted candidates for '],
    'profile.html': ['Ask TALIA about this person', '']
  };
  let taliaPrompt = '';
  window.setTaliaContext = (label, prompt) => {
    talia.querySelector('span').textContent = label || 'Ask TALIA';
    talia.title = prompt || 'Ask TALIA';
    taliaPrompt = prompt || '';
  };
  window.setTaliaContext(...(window.TALIA_CONTEXT || taliaDefaults[page] || []));
  document.querySelector('.topbar-right').prepend(talia);

  // Ask TALIA panel: her own web chat (chat.example.com, behind Cloudflare Access) in embed mode.
  // Her login, allowlist and conversations stay hers; this page only frames it.
  const TALIA_URL = 'https://chat.example.com';
  const panel = document.createElement('aside');
  panel.className = 'talia-panel'; panel.id = 'talia-panel'; panel.setAttribute('aria-label', 'Ask TALIA'); panel.hidden = true;
  panel.innerHTML = `<div class="talia-head"><div><b>TALIA</b><span>Talent analytics assistant</span></div>
      <a href="${TALIA_URL}" target="_blank" rel="noopener" title="Open TALIA in a new tab"><i class="ph ph-arrow-square-out" aria-hidden="true"></i></a>
      <button type="button" class="talia-close" aria-label="Close TALIA"><i class="ph ph-x" aria-hidden="true"></i></button></div>
    <div class="talia-body"><iframe title="TALIA chat" allow="clipboard-write"></iframe></div>
    <p class="talia-note">Not loading? <a href="${TALIA_URL}" target="_blank" rel="noopener">Sign in to TALIA</a> in a new tab, then reopen this panel.</p>`;
  document.body.append(panel);
  const frame = panel.querySelector('iframe');
  let taliaReady = false, pending = null, readyTimer = 0;
  // Cloudflare's sign-in page cannot be shown inside a frame (the panel then says
  // "refused to connect"). If TALIA has not said she is ready a few seconds after loading,
  // cover the frame with a button that opens her sign-in in a normal tab, and reload the
  // panel when the user comes back to this tab.
  const gate = document.createElement('div');
  gate.className = 'talia-gate'; gate.hidden = true;
  gate.innerHTML = `<p><b>Sign in to TALIA</b></p><p>TALIA asks for her own sign-in. Open it in a new tab, sign in, then come back here.</p>
    <button type="button" class="talia-gate-btn">Open TALIA sign-in</button>`;
  panel.querySelector('.talia-body').append(gate);
  const loadTalia = () => {
    frame.src = TALIA_URL + '/?embed=1';
    clearTimeout(readyTimer);
    readyTimer = setTimeout(() => { if (!taliaReady) gate.hidden = false; }, 6000);
  };
  gate.querySelector('.talia-gate-btn').onclick = () => window.open(TALIA_URL, '_blank', 'noopener');
  window.addEventListener('focus', () => { if (!gate.hidden && !taliaReady && !panel.hidden) { gate.hidden = true; loadTalia(); } });
  window.addEventListener('message', (e) => {
    if (e.origin !== TALIA_URL || !e.data || e.data.type !== 'talia:ready') return;
    taliaReady = true; panel.classList.add('ready'); gate.hidden = true; clearTimeout(readyTimer);
    if (pending) { frame.contentWindow.postMessage({ type: 'talia:prefill', text: pending }, TALIA_URL); pending = null; }
  });
  const openTalia = (text) => {
    if (!frame.src) loadTalia();
    panel.hidden = false; document.body.classList.add('talia-open'); talia.setAttribute('aria-expanded', 'true');
    if (text) { if (taliaReady) frame.contentWindow.postMessage({ type: 'talia:prefill', text }, TALIA_URL); else pending = text; }
  };
  const closeTalia = () => { panel.hidden = true; document.body.classList.remove('talia-open'); talia.setAttribute('aria-expanded', 'false'); talia.focus(); };
  talia.setAttribute('aria-controls', 'talia-panel'); talia.setAttribute('aria-expanded', 'false');
  talia.onclick = () => (panel.hidden ? openTalia(taliaPrompt) : closeTalia());
  panel.querySelector('.talia-close').onclick = closeTalia;
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !panel.hidden) closeTalia(); });
  window.askTalia = openTalia;
  // One account badge: avatar + name, with the email and Sign out in its menu.
  const user = (typeof pbGetUser === 'function' && pbGetUser()) || {};
  const email = user.email || '';
  const name = user.name || email.split('@')[0] || 'Account';
  const initials = name.replace(/[^A-Za-z ]/g, ' ').trim().split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join('') || 'TI';
  const account = document.createElement('div'); account.className = 'workspace-account';
  account.innerHTML = `<button type="button" class="workspace-account-btn" aria-haspopup="menu" aria-expanded="false" aria-controls="account-menu">
      <span class="workspace-account-avatar" aria-hidden="true">${initials}</span><span class="workspace-account-name"></span><i class="ph ph-caret-down" aria-hidden="true"></i></button>
    <div class="workspace-account-menu" id="account-menu" role="menu" hidden>
      <div class="workspace-account-who"><b></b><span></span></div>
      <a role="menuitem" class="workspace-account-link" href="data-status.html"><i class="ph ph-chart-bar" aria-hidden="true"></i> Data status</a>
      <a role="menuitem" class="workspace-account-link" href="sources.html"><i class="ph ph-globe-hemisphere-west" aria-hidden="true"></i> Sources</a>
      <button type="button" role="menuitem" class="workspace-account-signout"><i class="ph ph-sign-out" aria-hidden="true"></i> Sign out</button>
    </div>`;
  account.querySelector('.workspace-account-name').textContent = name;
  account.querySelector('.workspace-account-who b').textContent = name;
  account.querySelector('.workspace-account-who span').textContent = email;
  if (user.role === 'admin') {
    const manageUsers = document.createElement('a'); manageUsers.id = 'user-management-link';
    manageUsers.href = 'users.html'; manageUsers.className = 'workspace-account-link'; manageUsers.setAttribute('role', 'menuitem');
    manageUsers.innerHTML = '<i class="ph ph-users-three" aria-hidden="true"></i> User Management';
    account.querySelector('.workspace-account-signout').before(manageUsers);
  }
  const accountBtn = account.querySelector('.workspace-account-btn'), accountMenu = account.querySelector('.workspace-account-menu');
  const setAccount = (open) => { accountMenu.hidden = !open; accountBtn.setAttribute('aria-expanded', String(open)); };
  accountBtn.onclick = (e) => { e.stopPropagation(); setAccount(accountMenu.hidden); };
  account.querySelector('.workspace-account-signout').onclick = () => pbLogout();
  document.addEventListener('click', (e) => { if (!account.contains(e.target)) setAccount(false); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') setAccount(false); });
  // Browsers autofill the saved login into the first text box they find. Filters must start
  // empty and never hold the user's own email or username.
  // Chrome may ignore autocomplete="off" for saved logins, so boxes stay read-only (never
  // autofilled) until the user focuses them; a login-looking value is cleared unless typed.
  const own = new Set([email, email.split('@')[0], user.username].filter(Boolean).map(v => v.toLowerCase()));
  const looksLikeLogin = (v) => own.has(v.trim().toLowerCase()) || /^\S+@\S+\.\S+$/.test(v.trim());
  const clearIfLogin = (el) => {
    if (el.value && !el.dataset.typed && looksLikeLogin(el.value)) { el.value = ''; el.dispatchEvent(new Event('input', { bubbles: true })); }
  };
  const guard = (el) => {
    if (el.dataset.noAutofill) return;
    el.dataset.noAutofill = '1';
    el.setAttribute('autocomplete', 'off');
    if (!el.readOnly && !el.disabled) {
      el.readOnly = true;
      const unlock = () => { el.readOnly = false; clearIfLogin(el); };
      el.addEventListener('focus', unlock); el.addEventListener('pointerdown', unlock);
    }
    el.addEventListener('keydown', () => { el.dataset.typed = '1'; });
  };
  const scrub = () => document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])').forEach((el) => {
    if (el.dataset.autofillGuard === 'off') return;
    guard(el); clearIfLogin(el);
  });
  scrub(); [300, 1000, 2500, 5000].forEach((ms) => setTimeout(scrub, ms));
  const authBox = document.getElementById('auth-btn')?.parentElement;
  if (authBox) authBox.style.display = "none";
  document.querySelector('.topbar-right').append(account);
  // Child pages keep their own hero (a profile's heading is the person's name).
  if(!children[page]){
    const container=document.querySelector('.main-col') || document.querySelector('.wrap') || document.querySelector('.layout');
    let heading=container.querySelector('h1');
    if(!heading){const hero=document.createElement('header');hero.className='workspace-heading';hero.innerHTML='<h1></h1><p></p>';container.before(hero);heading=hero.querySelector('h1');hero.querySelector('p').textContent=description;}
    heading.textContent=title;heading.classList.add('workspace-title');
    const kicker=document.createElement('div');kicker.className='workspace-kicker';kicker.textContent=section;heading.before(kicker);
  }
  if(page==='directory.html'){
    const rail=document.querySelector('.filter-rail');const button=document.createElement('button');button.type='button';button.className='workspace-filter-toggle';button.textContent='More filters';button.setAttribute('aria-expanded','false');
    button.onclick=()=>{const open=document.body.classList.toggle('filters-open');button.setAttribute('aria-expanded',String(open));};
    document.querySelector('.dir-toolbar').append(button);
    // The open panel covers its own toggle, so it carries a close button of its own.
    const close=document.createElement('button');close.type='button';close.className='filter-rail-close';close.setAttribute('aria-label','Close filters');close.title='Close filters (Esc)';close.innerHTML='<i class="ph ph-x" aria-hidden="true"></i>';
    close.onclick=()=>{document.body.classList.remove('filters-open');button.setAttribute('aria-expanded','false');button.focus();};
    rail.querySelector('.filter-rail-header')?.append(close);
    const term=new URLSearchParams(location.search).get('q');if(term){const input=document.querySelector('#filter-name');if(input){input.value=term;input.dispatchEvent(new Event('input',{bubbles:true}));}}
  }
  document.addEventListener('keydown',e=>{if(e.key==='Escape'){document.body.classList.remove('nav-open','filters-open');toggle.setAttribute('aria-expanded','false');document.querySelector('.workspace-filter-toggle')?.setAttribute('aria-expanded','false');}});
  if(page==='relationships.html'){
    document.querySelector('.layout').children[1].classList.add('workspace-graph-column');
  }
  // Column help: an "i" beside a table heading opens a short plain-language definition of that column
  // in the talent context. The heading itself still sorts; only the icon opens the note.
  const HELP = {
    'directory.html': {
      'talent': 'The person. The list opens with fuller records first, then A\u2013Z by name (ignoring titles such as Dato\u2019 or Dr).',
      'current position': 'Their main current role as recorded from official sources. Someone can hold several roles; this is the primary one.',
      'organisation': 'The organisation where that main current role is held.',
      'stage': 'Career stage on the profile: Executive, Senior Executive, Portfolio or Pinnacle. Portfolio and Pinnacle are the most senior and carry the most weight when candidates are ranked for succession.',
      'experience': 'Total years of working experience recorded for the person. Blank means unknown, not zero.',
      'boards': 'How many board seats the person holds now.',
      'availability': 'How open the person is likely to be to a new seat: Low, Mid, High or Unknown. An active CEO or chairman is normally Low. It is a signal from the record, not something the person has said.'
    },
    'company.html': {
      'company': 'A tracked organisation. Open one to see the people who hold current roles there.',
      'sector': 'The sector family the organisation belongs to (12 families, for example Banking & Finance). The exact recorded sector shows on hover.',
      'total talents': 'People with a current role at this organisation, each counted once.',
      'board': 'Directors, chairmen and non-executive directors. A person who is both a director and an executive appears in both this column and Management.',
      'management': 'CEO, C-suite, heads of function and senior management. A person who is both a director and an executive appears in both this column and Board.',
      'other': 'Advisers, committee members and other roles.',
      'country': 'The country the organisation is registered in.',
      'site': 'A link to the organisation\u2019s own website.'
    },
    'pathways.html': {
      'person': 'The leader. Click the name to open their profile.',
      'now': 'Where they are now: current role, organisation and the year it started.',
      'came from': 'The role and organisation held immediately before the current one, and the sector it was in.',
      'flags': 'Why the person is on the list. Climbing: a higher seat than the last one, started in the last two years. Recent move: current role started in the last two years. Changed sector, Executive to board, Adding boards, Nearing exit and Between roles are also shown. A flag says the record shows a move, not what the person intends.',
      'reach': 'How many people they are linked to through shared boards and careers, using links at confidence 0.7 or higher. Wide is the top quarter of the network, medium the middle, narrow the rest. It shows how far their network could carry a candidacy.'
    },
    'relationships.html': {
      'name': 'The person connected to the one you are looking at. Click a row to open their profile.',
      'role': 'Their main current role.',
      'organisation': 'Their main current organisation.',
      'sector': 'The sector of that organisation. It is also the dot colour in the graph.',
      'conn.': 'How many people they are directly connected to, at the confidence and link types you have selected. More connections means a wider network.',
      'confidence': 'How sure we are the link is real, from 0 to 1. Co-director (sit together on two or more boards) 0.95; board interlock 0.9 with overlapping years, 0.7 without; same organisation at the same time 0.85; shared employer 0.6; shared education 0.55.'
    }
  };
  const help = HELP[page];
  if (help) {
    let pop = null;
    const closePop = () => { if (pop) { pop.remove(); pop = null; } };
    const label = el => { const c = el.cloneNode(true); c.querySelectorAll('.sort-icon,.hdr-help,input').forEach(n => n.remove()); return c.textContent.trim().toLowerCase(); };
    const decorate = () => {
      document.querySelectorAll('thead th, .lf-head > span').forEach(el => {
        if (el.querySelector('.hdr-help')) return;
        const key = label(el);
        if (!help[key]) return;
        const b = document.createElement('button');
        b.type = 'button'; b.className = 'hdr-help'; b.textContent = 'i'; b.dataset.key = key;
        b.setAttribute('aria-label', 'What is ' + el.textContent.trim() + '?');
        el.appendChild(b);
      });
    };
    document.addEventListener('click', e => {
      const b = e.target.closest && e.target.closest('.hdr-help');
      if (!b) { if (!e.target.closest('.hdr-pop')) closePop(); return; }
      e.stopPropagation(); e.preventDefault();
      const same = pop && pop.dataset.key === b.dataset.key;
      closePop();
      if (same) return;
      pop = document.createElement('div');
      pop.className = 'hdr-pop'; pop.dataset.key = b.dataset.key; pop.setAttribute('role', 'note');
      const title = document.createElement('b'); title.textContent = label(b.parentElement).replace(/^./, c => c.toUpperCase());
      const text = document.createElement('p'); text.textContent = help[b.dataset.key];
      pop.append(title, text);
      document.body.appendChild(pop);
      const r = b.getBoundingClientRect(), w = pop.offsetWidth;
      pop.style.top = (window.scrollY + r.bottom + 8) + 'px';
      pop.style.left = Math.max(8, Math.min(window.scrollX + r.left - 12, window.scrollX + document.documentElement.clientWidth - w - 8)) + 'px';
    }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape') closePop(); });
    window.addEventListener('scroll', closePop, { passive: true });
    let queued = false;
    new MutationObserver(() => { if (!queued) { queued = true; requestAnimationFrame(() => { queued = false; decorate(); }); } })
      .observe(document.body, { childList: true, subtree: true });
    decorate();
  }
})();
