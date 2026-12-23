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
const calls=[];let response;
const context=vm.createContext({console,URLSearchParams,location:{hash:'#token='+'a'.repeat(43)},document:{getElementById:id=>{assert(elements.has(id),`missing id ${id}`);return elements.get(id)},documentElement:{dataset:{}},createElement:()=>new Element(),querySelectorAll:()=>[]},matchMedia:()=>({matches:false}),localStorage:{getItem:()=>null,setItem(){}},window:{addEventListener(){}},confirm:()=>true,setTimeout,clearTimeout,fetch:async(url,opts)=>{calls.push(JSON.parse(opts.body));return {ok:true,json:async()=>response}}});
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
(async()=>{await run("$('save').onclick()");assert.equal(calls.at(-1).op,'save');assert.equal(calls.at(-1).ids.length,10);assert.equal(calls.at(-1).revision,'rev');assert.equal(run('saved'),true);assert(!Object.hasOwn(calls.at(-1),'files'));console.log('Selector UI: size modes, ranges, exclusion, pagination, folders, filters, undo, and ID-only save passed');})().catch(e=>{console.error(e);process.exitCode=1});
