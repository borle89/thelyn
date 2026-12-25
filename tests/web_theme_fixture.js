const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync(0,'utf-8');
const storage = new Map();
function makePage({broken=false}={}) {
  const events = {};
  const root={dataset:{theme:'dark'}};
  const select={value:'dark',addEventListener:(name,cb)=>events.change=cb};
  const meta={content:'#11181f'};
  const document={documentElement:root,getElementById:()=>select,querySelector:()=>meta,
    addEventListener:(name,cb)=>events[name]=cb};
  const localStorage={getItem:key=>{if(broken) throw Error();return storage.get(key)},
    setItem:(key,value)=>{if(broken) throw Error();storage.set(key,value)}};
  vm.runInNewContext(script,{document,localStorage});
  events.DOMContentLoaded();
  return {root,select,meta,change:value=>{select.value=value;events.change()}};
}
let page=makePage();
assert.equal(page.root.dataset.theme,'dark');
page.change('light');
assert.equal(page.root.dataset.theme,'light');
assert.equal(page.meta.content,'#f7fafb');
assert.equal(storage.get('thelyn-theme'),'light');
page=makePage();
assert.equal(page.root.dataset.theme,'light');
assert.equal(page.select.value,'light');
page.change('dark');
assert.equal(makePage().root.dataset.theme,'dark');
storage.set('thelyn-theme','invalid');
assert.equal(makePage().root.dataset.theme,'dark');
assert.equal(makePage({broken:true}).root.dataset.theme,'dark');
storage.delete('thelyn-theme');
storage.set('thelyn.theme','light');
assert.equal(makePage().root.dataset.theme,'light');
