const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.join(__dirname,'..'),menu=JSON.parse(fs.readFileSync(path.join(root,'root/usr/share/luci/menu.d/luci-app-routepilot.json')));
const source=fs.readFileSync(path.join(root,'htdocs/luci-static/resources/view',menu['admin/services/routepilot/cloudflare'].action.path+'.js'),'utf8');
const workspaceName=source.match(/require routepilot\.(page_workspace_[a-f0-9]{12}) as pageWorkspace/)[1];
const workspace=fs.readFileSync(path.join(root,'htdocs/luci-static/resources/routepilot',workspaceName+'.js'),'utf8');
class Base{};Base.extend=function(props){class Module extends this{};Object.assign(Module.prototype,props);return Module;};
const helper=source.match(/require routepilot\.(feedback_[0-9a-f]+) as feedback/)[1];
const Feedback=new Function('baseclass',fs.readFileSync(path.join(root,'htdocs/luci-static/resources/routepilot',helper+'.js'),'utf8'))(Base),feedback=new Feedback();
const a=workspace.indexOf('  function observationCurrent('),b=workspace.indexOf('  function updateCenter(',a);assert.ok(a>=0&&b>a);
const current=new Function('feedback',workspace.slice(a,b)+';return observationCurrent;')(feedback);
const st={state:'running',time:Date.now()/1000,runtime_id:'r',generation:'g',applied_nonce:'n',exit:'usa',backend:'masque'},row={...st,state:'done',ip:'8.8.8.8',country:'US'};
assert.equal(current(row,st),true);
for(const key of ['runtime_id','generation','applied_nonce','exit','backend','endpoint_generation'])assert.equal(current({...row,[key]:'different'},st),false);
assert.equal(current({...row,time:Date.now()/1000-301},st),false);assert.equal(current(row,{...st,state:'error'}),false);
// Argon checks the presence of title, not hidden. Keep every original
// endpoint addressable but never expose a second menu beside the V3 bar.
const base='admin/services/routepilot';
assert.equal(menu[base].title,'imOK 分流助手');
for (const page of ['overview','runtime','cloudflare','clients','rules','backup']) {
  assert.equal(menu[base+'/'+page].action.path,menu[base].action.path);
}
for (const [key,item] of Object.entries(menu)) {
  if (!key.startsWith(base+'/')) continue;
  assert.equal('title' in item,false,key+' would flash in Argon');
  assert.equal(item.hidden,true,key);
}
assert.ok(/L.require\('routepilot\.clients_[a-f0-9]{12}'\)/.test(source),'Client access must be lazy-loaded separately');
console.log('Center: country observations expire and bind runtime/line; single LuCI entry and preserved V3 routes');
