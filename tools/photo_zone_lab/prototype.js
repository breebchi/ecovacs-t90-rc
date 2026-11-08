(function(root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root.document) api.mount(root);
})(typeof globalThis !== 'undefined' ? globalThis : this, function() {
  'use strict';
  class Selection {
    constructor(changed = () => {}) {
      this.changed = changed; this.generation = 0; this.photoGeneration = 0;
      this.inputTokens = {}; this.inputs = {}; this.points = []; this.angle = 0;
      this.image = null; this.decoding = false; this.pending = false;
      this.alignment = null; this.zone = null; this.status = 'Load the synthetic demo, or choose a photo, both profiles, and a matched snapshot.';
    }
    invalidate(message) {
      this.generation++; this.pending = false; this.alignment = null;
      this.zone = null; this.points = []; if (message) this.status = message;
      this.changed();
    }
    beginInput(key) {
      const token = (this.inputTokens[key] || 0) + 1; this.inputTokens[key] = token;
      delete this.inputs[key]; this.invalidate(`Loading ${key}…`); return token;
    }
    acceptInput(key, token, value) {
      if (this.inputTokens[key] !== token) return false;
      this.inputs[key] = value; this.invalidate(`${key} loaded. Align to continue.`); return true;
    }
    beginPhoto() {
      this.photoGeneration++; this.image = null; delete this.inputs.image;
      this.decoding = true; this.invalidate('Decoding photo…'); return this.photoGeneration;
    }
    acceptPhoto(token, base64, image) {
      if (token !== this.photoGeneration) return false;
      this.image = image; this.inputs.image = base64; this.decoding = false;
      this.invalidate('Photo loaded. Load matching profiles and snapshot, then align.'); return true;
    }
    failPhoto(token, message) {
      if (token !== this.photoGeneration) return;
      this.image = null; delete this.inputs.image; this.decoding = false; this.invalidate(message);
    }
    ready() { return !this.decoding && !!this.image && ['image','camera','reference','snapshot','capture'].every(k => !!this.inputs[k]) && Number.isFinite(this.inputs.capture.captured_at) && this.inputs.capture.stationary_confirmed === true; }
    add(point) {
      if (!this.alignment || this.pending || this.zone) return;
      this.points.push(point); this.generation++; this.status = `${this.points.length} vertices. Finish to preview on the map.`; this.changed();
    }
    edit(clear = false) {
      this.generation++; this.pending = false; this.zone = null;
      if (clear) this.points = []; else this.points.pop();
      this.status = 'Polygon changed. Finish to update the map preview.'; this.changed();
    }
    async request(kind, post) {
      if (!this.ready() || this.pending || (kind === 'zone' && (!this.alignment || this.points.length < 3))) return;
      const generation = ++this.generation;
      this.pending = true; this.zone = null;
      if (kind === 'align') { this.alignment = null; this.points = []; }
      this.status = kind === 'align' ? 'Detecting reference and aligning…' : 'Projecting floor polygon…'; this.changed();
      const body = JSON.parse(JSON.stringify(this.inputs));
      if (kind === 'zone') body.polygon_pixels = this.points.map(p => p.slice());
      try {
        const result = await post(`/api/${kind}`, body);
        if (generation !== this.generation) return;
        if (kind === 'align') { this.alignment = result.alignment; this.status = 'Aligned. Draw the target floor polygon on the photo.'; }
        else { this.zone = result; this.status = 'Draft zone ready. Inspect the proposed envelope before exporting. Physical coverage is unmeasured.'; }
      } catch (error) {
        if (generation !== this.generation) return;
        this.status = error.message;
      } finally { if (generation === this.generation) { this.pending = false; this.changed(); } }
    }
  }
  function originalPixel(rect, width, height, clientX, clientY) {
    return [Math.max(0,Math.min(width,(clientX-rect.left)*width/rect.width)), Math.max(0,Math.min(height,(clientY-rect.top)*height/rect.height))];
  }
  function timestamp(value) {
    const text = value.trim();
    if (!text) return null;
    const unix = /^[+-]?\d+(\.\d+)?$/.test(text);
    if (!unix && !/T.*(?:Z|[+-]\d{2}:\d{2})$/i.test(text)) throw Error('Capture and interval times require an explicit timezone (Z or +01:00), or Unix seconds.');
    const result = unix ? Number(text) : Date.parse(text)/1000;
    if (!Number.isFinite(result)) throw Error('Capture or interval timestamp is invalid.');
    return result;
  }
  function mount(root) {
    const doc = root.document, $ = id => doc.getElementById(id);
    const state = new Selection(render); let cursor = null, demoToken = 0, demoLoading = false;
    const photo = $('photoCanvas'), map = $('mapCanvas');
    async function json(url, body) {
      const response = await root.fetch(url, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const value = await response.json();
      if (!response.ok) throw Error(typeof value.error === 'string' ? value.error : (value.detail || JSON.stringify(value)));
      return value;
    }
    function setupCanvas(canvas) {
      const rect = canvas.getBoundingClientRect(), width = rect.width || 800, height = rect.height || 600;
      const dpr = root.devicePixelRatio || 1;
      canvas.width = Math.round(width*dpr); canvas.height = Math.round(height*dpr);
      const ctx = canvas.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,width,height);
      return {ctx,width,height};
    }
    function path(ctx, points, color, closed = true, dash = []) {
      if (!points?.length) return;
      ctx.beginPath(); ctx.setLineDash(dash); ctx.strokeStyle = color; ctx.lineWidth = 2;
      points.forEach(([x,y],i) => i ? ctx.lineTo(x,y) : ctx.moveTo(x,y));
      if (closed) ctx.closePath(); ctx.stroke(); ctx.setLineDash([]);
    }
    function render() {
      $('status').textContent = state.status;
      $('align').disabled = !state.ready() || state.pending;
      $('finish').disabled = !state.alignment || state.points.length < 3 || state.pending || !!state.zone;
      $('undo').disabled = !state.points.length; $('clear').disabled = !state.points.length;
      $('export').disabled = !state.zone || state.pending || state.decoding;
      $('rotate').disabled = !state.inputs.snapshot;
      if (photo.style) photo.style.aspectRatio = state.image ? `${state.image.naturalWidth}/${state.image.naturalHeight}` : '4/3';
      const p = setupCanvas(photo);
      if (state.image) {
        p.ctx.drawImage(state.image,0,0,p.width,p.height);
        const project = ([x,y]) => [x*p.width/state.image.naturalWidth,y*p.height/state.image.naturalHeight];
        path(p.ctx,state.alignment?.corners?.map(project),'#12a556');
        path(p.ctx,state.points.map(project),'#1764b3',!!state.zone);
        state.points.forEach(point => { const [x,y]=project(point); p.ctx.beginPath();p.ctx.arc(x,y,4,0,Math.PI*2);p.ctx.fillStyle='#1764b3';p.ctx.fill(); });
        if (cursor && state.alignment) { const [x,y]=project(cursor);path(p.ctx,[[x-7,y],[x+7,y]],'#c71554',false);path(p.ctx,[[x,y-7],[x,y+7]],'#c71554',false); }
      }
      const m = setupCanvas(map), scene = state.inputs.snapshot?.scene;
      if (scene) {
        try {
        const view = root.MapViewport.fitMap({...scene,angle_deg:(scene.angle_deg || 0)+state.angle},m.width,m.height);
        if (view) {
          const project = point => root.MapViewport.projectPoint(view,...point);
          for (const entry of scene.layers?.outline || []) path(m.ctx,entry.points.map(project),'#647782');
          for (const entry of scene.layers?.room || []) path(m.ctx,entry.points.map(project),'#b3c2cc');
          path(m.ctx,state.zone?.proposed_envelope_mm?.map(project),'#ce7200',true,[7,5]);
          path(m.ctx,state.zone?.polygon_mm?.map(project),'#1764b3');
        }
        } catch { $('status').textContent = 'Map snapshot cannot be previewed. Import a valid snapshot or read the gateway again.'; }
      }
      const areas = state.zone?.areas_mm2;
      $('details').textContent = areas ? `Draft · polygon ${(areas.polygon/1e6).toFixed(3)} m² · proposed envelope ${(areas.envelope/1e6).toFixed(3)} m² · extra ${(areas.extra/1e6).toFixed(3)} m²\nMap context: ${JSON.stringify(state.zone.map_context)}\nGeometric containment only; executable zone support and physical accuracy are unverified.` : '';
    }
    function cancelDemo() {
      demoToken++;
      if (demoLoading) { demoLoading = false; state.failPhoto(state.photoGeneration,'Demo loading cancelled. Choose a photo or retry the demo.'); state.photoGeneration++; }
    }
    function clearCapture() {
      delete state.inputs.capture;
      for (const id of ['captured_at','stationary_from','stationary_until']) $(id).value = '';
      $('stationary_confirmed').checked = false;
    }
    function capture() {
      delete state.inputs.capture;
      try {
        const value = {captured_at:timestamp($('captured_at').value),stationary_confirmed:$('stationary_confirmed').checked};
        if ($('stationary_from').value || $('stationary_until').value) value.stationary_interval = [timestamp($('stationary_from').value),timestamp($('stationary_until').value)];
        state.inputs.capture = value;
        state.invalidate('Capture information changed. Confirm the matched stationary pose, then align again.');
      } catch (error) { state.invalidate(error.message); }
    }
    for (const id of ['captured_at','stationary_confirmed','stationary_from','stationary_until']) $(id).onchange = () => { cancelDemo(); capture(); };
    async function decode(base64, token, label) {
      const image = new root.Image();
      image.onload = () => { if (state.acceptPhoto(token,base64,image)) {$('source').textContent = label; cursor = null; render();} };
      image.onerror = () => state.failPhoto(token,'Photo could not be decoded. Choose another PNG or JPEG.');
      image.src = `data:image/png;base64,${base64}`;
    }
    $('photo').onchange = async event => {
      cancelDemo(); clearCapture(); const token = state.beginPhoto(); cursor = null; $('source').textContent = 'No photo loaded';
      const file = event.target.files[0];
      if (!file) {state.failPhoto(token,'Choose a photo.');return;}
      try {
        if (file.size > 20*1024*1024) throw Error('Photo exceeds 20 MiB. Export a smaller original image and matching camera profile.');
        const data = await new Promise((resolve,reject) => {const reader = new root.FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('Photo could not be read.'));reader.readAsDataURL(file);});
        if (token === state.photoGeneration) await decode(data.split(',')[1],token,'Real photo · draft');
      } catch(error) {state.failPhoto(token,error.message);}
    };
    for (const key of ['camera','reference','snapshot']) $(key).onchange = async event => {
      cancelDemo(); const token=state.beginInput(key), file=event.target.files[0];
      if (!file) {state.status=`Choose ${key} JSON.`;render();return;}
      try {state.acceptInput(key,token,JSON.parse(await file.text()));}
      catch(error) {if(state.inputTokens[key]===token){state.status=`Cannot load ${key}: ${error.message}`;render();}}
    };
    $('demo').onclick = async () => {
      cancelDemo(); clearCapture(); $('source').textContent = 'No photo loaded'; demoLoading=true; const token=demoToken, photoToken=state.beginPhoto();
      for (const key of ['camera','reference','snapshot']) state.beginInput(key);
      try {
        const demo=await json('/api/demo'); if(token!==demoToken)return;
        Object.assign(state.inputs,{camera:demo.camera,reference:demo.reference,snapshot:demo.snapshot,capture:demo.capture});
        $('captured_at').value=new Date(demo.capture.captured_at*1000).toISOString(); $('stationary_confirmed').checked=demo.capture.stationary_confirmed;
        $('stationary_from').value=demo.capture.stationary_interval?.[0] ?? ''; $('stationary_until').value=demo.capture.stationary_interval?.[1] ?? '';
        demoLoading=false;
        await decode(demo.image,photoToken,'Synthetic demo · draft');
      } catch(error) {if(token===demoToken){demoLoading=false;state.failPhoto(photoToken,error.message);}}
    };
    $('gateway').onclick = async () => {
      cancelDemo(); const token=state.beginInput('snapshot');
      try {state.acceptInput('snapshot',token,await json('/api/snapshot'));}
      catch(error) {if(state.inputTokens.snapshot===token){state.status=`Gateway snapshot unavailable: ${error.message}. Import a matched snapshot or load the demo.`;render();}}
    };
    $('align').onclick=()=>state.request('align',json);
    $('finish').onclick=()=>state.request('zone',json);
    $('undo').onclick=()=>state.edit(); $('clear').onclick=()=>state.edit(true);
    $('rotate').onclick=()=>{state.angle=(state.angle+90)%360;render();};
    photo.onpointerdown=event=>{if(state.image)state.add(originalPixel(photo.getBoundingClientRect(),state.image.naturalWidth,state.image.naturalHeight,event.clientX,event.clientY));};
    photo.onkeydown=event=>{
      if(!state.image || !state.alignment)return;
      const width=state.image.naturalWidth,height=state.image.naturalHeight;
      cursor ||= [width/2,height/2];const step=event.shiftKey?25:2;
      const delta={ArrowLeft:[-step,0],ArrowRight:[step,0],ArrowUp:[0,-step],ArrowDown:[0,step]}[event.key];
      if(delta){event.preventDefault();cursor=[Math.max(0,Math.min(width,cursor[0]+delta[0])),Math.max(0,Math.min(height,cursor[1]+delta[1]))];render();}
      else if(event.key==='Enter'){event.preventDefault();state.add(cursor.slice());}
    };
    $('export').onclick=()=>{
      if(!state.zone || state.pending || state.decoding)return;
      const url=root.URL.createObjectURL(new root.Blob([JSON.stringify(state.zone,null,2)],{type:'application/json'}));
      const link=doc.createElement('a');link.href=url;link.download='photo-zone-draft.json';link.click();root.setTimeout(()=>root.URL.revokeObjectURL(url),1000);
    };
    root.addEventListener('resize',render);render();return state;
  }
  return {Selection,originalPixel,timestamp,mount};
});
