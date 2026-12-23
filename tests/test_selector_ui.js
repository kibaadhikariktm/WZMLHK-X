const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync(path.join(__dirname,'../web/templates/page.html'),'utf8');
const source=html.split('<script>')[1].split('</script>')[0];
const elements=new Map();
class Element {
 constructor(){this.value='';this.textContent='';this.children=[];this.style={};this.classList={toggle(){}};this.dataset={};this.disabled=false;this.hidden=false;this.handlers={};}
 append(...items){this.children.push(...items)}
 replaceChildren(...items){this.children=items}
 get firstElementChild(){if(!this.children.length)this.children.push(new Element());return this.children[0]}
 addEventListener(k,fn){this.handlers[k]=fn}
 setAttribute(){} setCustomValidity(){} showModal(){} close(){}
}
for(const m of html.matchAll(/\bid="([^"]+)"/g))elements.set(m[1],new Element());
const defaults={scope:'matches',budget:'50',method:'order',rangeMode:'first',pageSize:'50',sort:'order',type:'',complete:'',pin:'123456'};
for(const [k,v] of Object.entries(defaults))elements.get(k).value=v;
const calls=[];let response;const storage=new Map();
const context=vm.createContext({console,URLSearchParams,location:{hash:'#token='+'a'.repeat(43)},document:{getElementById:id=>{assert(elements.has(id),`missing id ${id}`);return elements.get(id)},documentElement:{dataset:{}},createElement:()=>new Element(),querySelectorAll:()=>[]},matchMedia:()=>({matches:false}),localStorage:{getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v)},TextEncoder,window:{addEventListener(){}},confirm:()=>true,setTimeout,clearTimeout,fetch:async(url,opts)=>{calls.push(JSON.parse(opts.body));return {ok:true,json:async()=>response}}});
vm.runInContext(source,context);
const run=s=>vm.runInContext(s,context), json=s=>JSON.parse(run(`JSON.stringify(${s})`));
const fixture={name:'Collection',engine:'qbittorrent',files:Array.from({length:1000},(_,i)=>({id:String(i),path:`Folder-${Math.floor(i/100)}/file-${i}.mp4`,size:2**30,selected:true,blocked:i===0,completed:0})),revision:'rev',version:0,saved:false,capacity:{free:300*2**30,reserve:20*2**30,other:30*2**30,available:250*2**30,safe_size:250*2**30,task_limit:null,scratch:0,unknown:0}};
context.fixture=fixture;run('adopt(fixture)');assert.equal(run('selected.size'),999);assert.equal(elements.get('rows').children.length,50);
elements.get('budget').value='50';run("$('applyBudget').onclick()");assert.equal(run('selected.size'),50);assert.equal(json('[...selected]')[0],'1');assert.equal(elements.get('meter').firstElementChild.style.width,'100%');
run("$('undo').onclick()");assert.equal(run('selected.size'),999);elements.get('range').value='10:20';run("$('applyRange').onclick()");assert.deepEqual(json('[...selected]'),Array.from({length:10},(_,i)=>String(i+11)));
elements.get('rangeMode').value='last';elements.get('range').value='3';run("$('applyRange').onclick()");assert.deepEqual(json('[...selected]'),['997','998','999']);
elements.get('rangeMode').value='alternate';run("$('applyRange').onclick()");assert.equal(run('selected.size'),500);
const sample=[{id:'a',size:8,order:0},{id:'b',size:5,order:1},{id:'c',size:2,order:2}];context.sample=sample;
assert.deepEqual(json("budgetSelection(sample,7,'order')"),{picked:[],sum:0});assert.deepEqual(json("budgetSelection(sample,7,'fill')"),{picked:['b','c'],sum:7});assert.deepEqual(json("budgetSelection(sample,7,'small')"),{picked:['c','b'],sum:7});
run("$('viewBtn').onclick()");assert.equal(elements.get('rows').children.length,10);run("folder='Folder-3';render()");assert.equal(elements.get('rows').children.length,50);
elements.get('search').value='file-301';run('render()');assert.equal(run('matching.length'),1);elements.get('search').value='';run('render()');
run("folderView=false;folder='';$('rangeMode').value='first';$('range').value='10:20';$('applyRange').onclick()");response={ok:true,count:10,size:10*2**30,version:1};
(async()=>{
 await run("$('save').onclick()");assert.equal(calls.at(-1).op,'save');assert.equal(calls.at(-1).ids.length,10);assert.equal(calls.at(-1).revision,'rev');assert.equal(run('saved'),true);assert(!Object.hasOwn(calls.at(-1),'files'));
 // Add respects the total size cap, then remove only selected files.
 run("selected=new Set(['1','2']);$('selectionMode').value='add';$('budget').value='5';$('applyBudget').onclick()");
 assert.deepEqual(json('[...selected]'),['1','2','3','4','5']);
 run("$('selectionMode').value='remove';$('budget').value='2';$('applyBudget').onclick()");
 assert.deepEqual(json('[...selected]'),['3','4','5']);
 run("$('selectionMode').value='add';$('budget').value='2';$('applyBudget').onclick()");
 assert.deepEqual(json('[...selected]'),['3','4','5']);
 run("$('selectionMode').value='replace';$('quickPreset').value='first10';$('applyQuick').onclick()");
 assert.equal(run('selected.size'),10);
 assert.equal(elements.get('diskRemaining').textContent,'10.00 GB');
 assert.equal(elements.get('diskHeadroom').textContent,'240.00 GB left');
 // Filter state is explicitly saved, not the current torrent or IDs.
 run("$('presetName').value='Small videos';$('type').value='video';$('budget').value='20';$('scope').value='all';$('savePreset').onclick()");
 const stored=JSON.parse(storage.get('selector-presets-v1'));
 assert.equal(stored[0].name,'Small videos');assert.equal(stored[0].settings.budget,'20');assert(!JSON.stringify(stored).includes('Folder-'));assert(!Object.hasOwn(stored[0],'ids'));
 run("$('budget').value='90';$('type').value='image';$('savedPreset').value='0';$('loadPreset').onclick()");
 assert.equal(elements.get('budget').value,'20');assert.equal(elements.get('type').value,'video');
 run("$('savedPreset').value='0';$('deletePreset').onclick()");assert.deepEqual(JSON.parse(storage.get('selector-presets-v1')),[]);
 // Retain stable selected IDs after renaming, dropping newly blocked IDs.
 run("selected=new Set(['1','2']);initial=new Set(['1','2']);$('type').value='';$('scope').value='matches';render()");
 const renamed=structuredClone(fixture);
 renamed.files[1].path='Folder-0/renamed.mp4';renamed.files[2].blocked=true;
 renamed.version=2;renamed.revision='rev2';renamed.rename_result={requested:2,renamed:2,warning:''};
 response={ok:true,...renamed};await run("doRename('rename_many',{renames:[{id:'1',name:'renamed.mp4'},{id:'2',name:'blocked.mp4'}]})");
 assert.deepEqual(json('[...selected]'),['1']);assert.equal(run('saved'),false);assert.equal(run('dirty'),true);assert.equal(run('byId.get("1").name'),'renamed.mp4');
 assert.equal(calls.at(-1).op,'rename_many');assert.equal(calls.at(-1).revision,'rev');
 assert.equal(run("proposedName('episode.mkv','episode','movie','PRE-','-HD')"),'PRE-movie-HD.mkv');
 run("selected=new Set(['1','3']);$('bulkRename').onclick();$('renameFind').value='renamed';$('renameReplace').value='file-3';updateBulkPreview()");
 assert.equal(elements.get('confirmBulkRename').disabled,true);
 run("$('renameFind').value='';$('renameReplace').value='';$('renamePrefix').value='PRE-';updateBulkPreview()");
 assert.equal(elements.get('confirmBulkRename').disabled,false);assert.equal(json('bulkPlan').length,2);
 // The review action clears filters without changing the chosen IDs.
 run("$('search').value='unlikely-to-match';render();$('reviewSelected').onclick()");
 assert.equal(run('matching.length'),2);assert.equal(run('selected.size'),2);assert.equal(run('tab'),'selected');
 console.log('Selector UI: old selection tests plus modes, storage, presets, bulk preview, rename retention and review passed');
})().catch(e=>{console.error(e);process.exitCode=1});
