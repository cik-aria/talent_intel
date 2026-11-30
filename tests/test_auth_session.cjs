const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../public/auth.js'), 'utf8');

function fixture() {
  const store = new Map([['pb_token','token-a'],['pb_user',JSON.stringify({id:'account-a'})]]);
  const handlers = {}, events = [], redirects = [];
  let rows = ['private'];
  const context = {
    location: {hostname:'localhost', pathname:'/directory.html', replace: url => redirects.push(url)},
    localStorage: {getItem:k=>store.get(k)||null, setItem:(k,v)=>store.set(k,v), removeItem:k=>store.delete(k)},
    document: {body:{style:{}}, addEventListener(){}, getElementById(){return null}},
    addEventListener: (name, fn) => handlers[name] = fn,
    dispatchEvent: event => events.push(event.type), Event: class {constructor(type){this.type=type}},
    indexedDB: {
      open() {
        const req = {};
        queueMicrotask(() => {req.result = {
          objectStoreNames:{contains:()=>true}, close(){},
          transaction(){const tx={objectStore:()=>({clear(){rows=[];queueMicrotask(()=>tx.oncomplete());}})};return tx;}
        };req.onsuccess();});
        return req;
      },
      deleteDatabase(){const req={};queueMicrotask(()=>req.onblocked?.());return req;}
    }
  };
  vm.createContext(context);vm.runInContext(source,context);
  return {context,store,handlers,events,redirects,rows:()=>rows};
}

test('logout clears a held private store before redirect and hides the old page',async()=>{
  const f=fixture(); await f.context.pbLogout();
  assert.equal(f.store.has('pb_token'),false);
  assert.deepEqual(f.rows(),[]);
  assert.equal(f.context.document.body.style.visibility,'hidden');
  assert.deepEqual(f.redirects,['login.html']);
  assert.ok(f.events.includes('talent-auth-change'));
});

test('cross-tab logout invalidates session and clears private rows',async()=>{
  const f=fixture(); const stamp=f.context.pbSessionStamp();
  f.store.delete('pb_token');f.store.delete('pb_user');
  await f.handlers.storage({key:'pb_token'});
  assert.equal(f.context.pbSessionIsCurrent(stamp),false);
  assert.deepEqual(f.rows(),[]);
  assert.deepEqual(f.redirects,['login.html']);
});

test('unrelated storage changes leave the session alone',async()=>{
  const f=fixture(); await f.handlers.storage({key:'shortlist'});
  assert.deepEqual(f.rows(),['private']);assert.deepEqual(f.redirects,[]);
});
