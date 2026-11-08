const {test} = require('node:test');
const assert = require('node:assert/strict');
const {Selection,originalPixel} = require('./prototype.js');
const viewport = require('../../web/viewport.js');
const deferred = () => {let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
function ready() {
  const state = new Selection();
  state.acceptPhoto(state.beginPhoto(),'first-image',{naturalWidth:1600,naturalHeight:1200});
  for(const key of ['camera','reference','snapshot','capture'])state.acceptInput(key,state.beginInput(key),key === 'capture' ? {id:key,captured_at:1793797200,stationary_confirmed:true} : {id:key});
  return state;
}
async function align(state) {await state.request('align',async()=>({alignment:{corners:[[1,2]]}}));}
function draw(state) {[[100,200],[300,200],[200,400]].forEach(point=>state.add(point));}

test('delayed, out-of-order and failed image loads never revive a prior selection',()=>{
  const state=ready(), old=state.beginPhoto(), latest=state.beginPhoto();
  assert.equal(state.ready(),false);
  state.acceptPhoto(latest,'latest',{});
  assert.equal(state.acceptPhoto(old,'old',{}),false);
  state.failPhoto(old,'old error');assert.equal(state.inputs.image,'latest');
  const failed=state.beginPhoto();state.failPhoto(failed,'could not decode');
  state.acceptPhoto(old,'old',{});assert.equal(state.image,null);assert.equal(state.ready(),false);assert.equal(state.zone,null);
});

test('profile and snapshot changes invalidate pending alignment and older JSON loads',async()=>{
  for(const key of ['camera','reference','snapshot','capture']) {
    const state=ready(), pending=deferred();const request=state.request('align',()=>pending.promise);
    const old=state.beginInput(key), current=state.beginInput(key);
    assert.equal(state.acceptInput(key,old,{id:'old'}),false);
    state.acceptInput(key,current,{id:'current'});
    pending.resolve({alignment:{id:'stale'}});await request;
    assert.equal(state.alignment,null);assert.equal(state.zone,null);assert.equal(state.inputs[key].id,'current');
  }
});

test('zone contains only current complete original-pixel polygon and matching inputs',async()=>{
  const state=ready();await align(state);draw(state);
  let body;
  await state.request('zone',async(url,value)=>{body=value;assert.equal(url,'/api/zone');return {polygon_pixels:value.polygon_pixels,image:value.image};});
  assert.deepEqual(state.zone.polygon_pixels,[[100,200],[300,200],[200,400]]);
  assert.equal(state.zone.image,'first-image');assert.equal(body.camera.id,'camera');
  state.edit();assert.equal(state.zone,null);assert.equal(state.points.length,2);
  state.add([250,450]);assert.equal(state.points.length,3);
  state.edit(true);assert.equal(state.points.length,0);assert.equal(state.zone,null);
});

test('undo, clear and input changes reject delayed zone success and error',async()=>{
  for(const change of [state=>state.edit(),state=>state.edit(true),state=>state.beginPhoto(),state=>state.beginInput('snapshot')]) {
    const state=ready();await align(state);draw(state);
    const pending=deferred(),request=state.request('zone',()=>pending.promise);
    change(state);const status=state.status;pending.resolve({polygon_mm:[[9,9]]});await request;
    assert.equal(state.zone,null);assert.equal(state.status,status);assert.equal(state.pending,false);
  }
  const state=ready(),pending=deferred(),request=state.request('align',()=>pending.promise);
  state.beginPhoto();const status=state.status;pending.reject(Error('stale failure'));await request;
  assert.equal(state.status,status);
});

test('photo decode state remains independent of request invalidation',()=>{
  const state=ready(),photo=state.beginPhoto();state.beginInput('camera');
  assert.equal(state.decoding,true);assert.equal(state.ready(),false);
  state.acceptPhoto(photo,'current',{});assert.equal(state.decoding,false);assert.equal(state.ready(),false);
});

test('CSS coordinates map to original pixels independently of DPR; rotation preserves saved coordinates',()=>{
  assert.deepEqual(originalPixel({left:10,top:20,width:800,height:600},1600,1200,110,170),[200,300]);
  assert.deepEqual(originalPixel({left:10,top:20,width:800,height:600},1600,1200,0,900),[0,1200]);
  const polygon=[[100,200],[300,200],[200,400]],before=JSON.stringify(polygon);
  const scene={bounds:{min_x:0,min_y:0,max_x:1000,max_y:1000},layers:{}};
  const first=viewport.fitMap({...scene,angle_deg:0},800,600),rotated=viewport.fitMap({...scene,angle_deg:90},800,600);
  assert.notDeepEqual(viewport.projectPoint(first,...polygon[0]),viewport.projectPoint(rotated,...polygon[0]));
  assert.equal(JSON.stringify(polygon),before);
});

test('alignment errors are actionable and recover with a fresh request',async()=>{
  const state=ready();await state.request('align',async()=>{throw Error('Expected marker not found');});
  assert.equal(state.pending,false);assert.equal(state.alignment,null);assert.match(state.status,/marker not found/);
  await align(state);assert.ok(state.alignment);assert.equal(state.zone,null);
});

function browser() {
  const elements=new Map(),images=[],requests=[];
  const context=new Proxy({}, {get:()=>()=>{},set:()=>true});
  const element=id=>{if(!elements.has(id))elements.set(id,{value:'',checked:false,disabled:false,textContent:'',getContext:()=>context,getBoundingClientRect:()=>({left:10,top:20,width:800,height:600})});return elements.get(id);};
  let download=null;
  const root={document:{getElementById:element,createElement:()=>({click(){download=this;}})},MapViewport:viewport,devicePixelRatio:2,
    FileReader:class {readAsDataURL(file){this.result='data:image/png;base64,real-image';this.onload();}},
    Image:class {naturalWidth=1600;naturalHeight=1200;set src(value){this.srcValue=value;images.push(this);}},
    fetch:(url,options)=>{const pending=deferred();requests.push({url,options,pending});return pending.promise;},
    addEventListener:()=>{},setTimeout:()=>{},Blob,URL:{createObjectURL:()=> 'blob:export',revokeObjectURL:()=>{}}};
  const state=require('./prototype.js').mount(root);
  return {state,element,images,requests,download:()=>download};
}
const response=value=>({ok:true,json:async()=>value});
const demo={image:'fake',camera:{id:'camera'},reference:{id:'ref'},snapshot:{scene:{bounds:{min_x:0,min_y:0,max_x:1000,max_y:1000},layers:{outline:[]}}},capture:{captured_at:1793797200,stationary_confirmed:true}};

test('browser demo, decode, align, touch selection, finish, rotate and export are wired',async()=>{
  const ui=browser(),load=ui.element('demo').onclick();ui.requests[0].pending.resolve(response(demo));await load;
  assert.equal(ui.element('align').disabled,true);ui.images[0].onload();assert.equal(ui.element('align').disabled,false);
  const align=ui.element('align').onclick();ui.requests[1].pending.resolve(response({alignment:{corners:[[10,10],[20,10],[20,20],[10,20]]}}));await align;
  for(const [clientX,clientY] of [[110,120],[210,120],[160,220]])ui.element('photoCanvas').onpointerdown({clientX,clientY});
  const finish=ui.element('finish').onclick(),body=JSON.parse(ui.requests[2].options.body);
  assert.deepEqual(body.polygon_pixels,[[200,200],[400,200],[300,400]]);
  const zone={polygon_pixels:body.polygon_pixels,polygon_mm:[[1,1],[2,1],[1,2]],proposed_envelope_mm:[[1,1],[2,1],[2,2],[1,2]],areas_mm2:{polygon:.5,envelope:1,extra:.5},map_context:{mid:'demo'}};
  ui.requests[2].pending.resolve(response(zone));await finish;assert.equal(ui.element('export').disabled,false);
  ui.element('rotate').onclick();assert.deepEqual(ui.state.zone,zone);
  ui.element('export').onclick();assert.equal(ui.download().download,'photo-zone-draft.json');
  ui.element('clear').onclick();assert.equal(ui.element('export').disabled,true);assert.equal(ui.state.zone,null);
});

test('browser cancels pending demo on profile change and ignores late demo and image',async()=>{
  const ui=browser(),old=ui.element('demo').onclick();
  await ui.element('camera').onchange({target:{files:[{text:async()=>'{"id":"real"}'}]}});
  ui.requests[0].pending.resolve(response(demo));await old;
  assert.equal(ui.images.length,0);assert.equal(ui.state.decoding,false);assert.equal(ui.state.inputs.camera.id,'real');
  const first=ui.element('demo').onclick();ui.requests[1].pending.resolve(response(demo));await first;
  const second=ui.element('demo').onclick();ui.requests[2].pending.resolve(response({...demo,image:'new'}));await second;
  ui.images[1].onerror();ui.images[0].onload();assert.equal(ui.state.image,null);assert.equal(ui.element('export').disabled,true);
});

test('switching from demo to a real photo requires new explicit capture evidence before alignment or export',async()=>{
  const ui=browser(),load=ui.element('demo').onclick();ui.requests[0].pending.resolve(response(demo));await load;ui.images[0].onload();
  assert.equal(ui.state.ready(),true);ui.state.zone={old:'demo'};ui.state.changed();
  await ui.element('photo').onchange({target:{files:[{size:100}]}});ui.images[1].onload();
  assert.equal(ui.element('source').textContent,'Real photo · draft');
  assert.equal(ui.element('captured_at').value,'');assert.equal(ui.element('stationary_confirmed').checked,false);
  assert.equal(ui.state.inputs.capture,undefined);assert.equal(ui.state.zone,null);
  assert.equal(ui.element('align').disabled,true);assert.equal(ui.element('export').disabled,true);
  ui.element('align').onclick();assert.equal(ui.requests.length,1);
  ui.element('captured_at').value='2026-11-04T14:00:00';ui.element('captured_at').onchange();
  assert.match(ui.element('status').textContent,/explicit timezone/);assert.equal(ui.element('align').disabled,true);
  ui.element('captured_at').value='2026-11-04T14:00:00+01:00';ui.element('captured_at').onchange();
  assert.equal(ui.element('align').disabled,true);
  ui.element('stationary_confirmed').checked=true;ui.element('stationary_confirmed').onchange();
  assert.equal(ui.element('align').disabled,false);assert.equal(ui.state.inputs.capture.captured_at,1793797200);
  assert.equal(ui.element('export').disabled,true);
});

test('capture timestamps require explicit timezone or finite Unix seconds',()=>{
  const {timestamp}=require('./prototype.js');
  assert.equal(timestamp('1793797200'),1793797200);
  assert.equal(timestamp('2026-11-04T13:00:00Z'),1793797200);
  assert.equal(timestamp('2026-11-04T14:00:00+01:00'),1793797200);
  assert.equal(timestamp(''),null);
  assert.throws(()=>timestamp('2026-11-04T14:00:00'),/timezone/);
  assert.throws(()=>timestamp('2026-11-04'),/timezone/);
  assert.throws(()=>timestamp('invalidZ'),/timezone/);
});

test('failed demo does not retain an accepted source label or old export evidence',async()=>{
  const ui=browser(),first=ui.element('demo').onclick();ui.requests[0].pending.resolve(response(demo));await first;ui.images[0].onload();
  const next=ui.element('demo').onclick();
  assert.equal(ui.element('source').textContent,'No photo loaded');
  assert.equal(ui.state.inputs.snapshot,undefined);assert.equal(ui.state.inputs.capture,undefined);
  ui.requests[1].pending.reject(Error('demo unavailable'));await next;
  assert.equal(ui.element('export').disabled,true);assert.equal(ui.element('source').textContent,'No photo loaded');assert.equal(ui.state.image,null);
});
