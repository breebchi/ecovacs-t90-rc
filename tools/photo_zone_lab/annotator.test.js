const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

async function annotator(autoLoad = true) {
  const elements = new Map();
  const context = new Proxy({}, {get: () => () => {}});
  function element(id) {
    if (!elements.has(id)) elements.set(id, {value:'', disabled:false, textContent:'',
      getContext:() => context, focus:() => {},
      getBoundingClientRect:() => ({left:10, top:20, width:800, height:700})});
    return elements.get(id);
  }
  const blobs = new Map();
  const images = [], revoked = [];
  let download = null;
  const scope = {
    document:{getElementById:element, createElement:() => ({click() {download = this;}})},
    URL:{createObjectURL(blob) {const key = `blob:${blobs.size}`; blobs.set(key, blob); return key;}, revokeObjectURL(url) {revoked.push(url);}},
    Image:class {naturalWidth=1600; naturalHeight=1400; set src(value) {this.url=value; images.push(this); if (autoLoad) this.onload();}},
    Blob, setTimeout:() => {},
  };
  const html = readFileSync(path.join(__dirname, '../photo_zone_annotator.html'), 'utf8');
  vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], scope);
  const points = [[0,0],[1000,0],[1000,1000],[0,1000],[250,250],[750,250],[750,750],[250,750]]
    .map((floor_mm,i) => ({id:String.fromCharCode(65+i), role:i<4?'calibration':'check', floor_mm, pixel:[9,9]}));
  await element('template').onchange({target:{files:[{text:async () => JSON.stringify({schema_version:1,
    floor_frame:'local-floor-mm', metadata:{}, points})}]}});
  return {element, blobs, images, revoked, download:() => download,
    select:name => element('photo').onchange({target:{files:name ? [{name}] : []}}),
    mark:() => {for (let i=0;i<8;i++) element('canvas').onclick({clientX:110+i*10, clientY:120+i*10});}};
}

test('photo annotations use original pixels, apply edits, undo, export and clear on image change', async () => {
  const ui = await annotator();
  const {element, blobs} = ui;
  element('photo').onchange({target:{files:[{name:'original.png'}]}});
  assert.equal(element('export').disabled, true);
  const edited = JSON.parse(element('ground').value); edited[4].floor_mm = [251,249];
  element('ground').value = JSON.stringify(edited);
  element('apply').onclick();
  element('run').value = 'ui-synthetic-test';
  for (let i=0;i<8;i++) element('canvas').onclick({clientX:110+i*10, clientY:120+i*10});
  assert.equal(element('export').disabled, false);
  element('undo').onclick();
  assert.equal(element('export').disabled, true);
  element('canvas').onclick({clientX:180, clientY:190});
  element('export').onclick();
  assert.ok(ui.download(), `export failed: ${element('status').textContent}`);
  const output = JSON.parse(await blobs.get(ui.download().href).text());
  assert.deepEqual(output.points[0].pixel, [200,200]);
  assert.deepEqual(output.points[4].floor_mm, [251,249]);
  assert.equal(output.image.width, 1600);
  assert.equal(output.image.name, 'original.png');
  assert.equal(output.run_id, 'ui-synthetic-test');
  element('photo').onchange({target:{files:[{name:'different.png'}]}});
  assert.equal(element('export').disabled, true);
  assert.match(element('status').textContent, /Next: A/);
});

test('delayed and failed photos block annotation and export until a fresh image is marked', async () => {
  const ui = await annotator(false);
  const {element, images} = ui;
  ui.select('first.png'); images[0].onload(); ui.mark();
  assert.equal(element('export').disabled, false);
  ui.select('failed.png');
  element('run').value = 'different-run';
  assert.equal(element('export').disabled, true);
  assert.equal(element('undo').disabled, true);
  ui.mark();
  assert.equal(element('points').textContent.split('unmarked').length - 1, 8);
  assert.equal(element('canvas').width, 0);
  element('export').onclick();
  assert.equal(ui.download(), null);
  images[1].onerror();
  assert.equal(element('export').disabled, true);
  assert.match(element('status').textContent, /could not be decoded/);
  ui.mark(); element('export').onclick();
  assert.equal(ui.download(), null);
  ui.select('retry.png'); images[2].onload();
  assert.equal(element('export').disabled, true);
  ui.mark(); element('export').onclick();
  const output = JSON.parse(await ui.blobs.get(ui.download().href).text());
  assert.equal(output.image.name, 'retry.png');
  assert.equal(output.run_id, 'different-run');
});

test('outdated load and error callbacks cannot replace the latest selection', async () => {
  const ui = await annotator(false);
  const {element, images} = ui;
  ui.select('older.png'); ui.select('latest.png');
  images[1].onload(); ui.mark();
  const status = element('status').textContent;
  images[0].onload(); images[0].onerror();
  assert.equal(element('status').textContent, status);
  assert.equal(element('export').disabled, false);
  element('run').value = 'latest'; element('export').onclick();
  const output = JSON.parse(await ui.blobs.get(ui.download().href).text());
  assert.equal(output.image.name, 'latest.png');
  assert.ok(ui.revoked.includes(images[0].url));
  assert.ok(ui.revoked.includes(images[1].url));
  ui.select('pending.png'); ui.select(null); images[2].onload();
  assert.equal(element('export').disabled, true);
});

test('an older successful load cannot revive a failed latest selection', async () => {
  const ui = await annotator(false);
  ui.select('older.png'); ui.select('broken.png');
  ui.images[1].onerror(); ui.images[0].onload();
  ui.mark();
  ui.element('run').value = 'failed'; ui.element('export').onclick();
  assert.equal(ui.element('export').disabled, true);
  assert.match(ui.element('status').textContent, /could not be decoded/);
  assert.equal(ui.download(), null);
});
