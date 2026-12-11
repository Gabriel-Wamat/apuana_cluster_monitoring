import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

function harness() {
  const elements = new Map();
  const el = id => {
    if (!elements.has(id)) elements.set(id, {value:'17109', innerHTML:'', textContent:'', hidden:false, classList:{add(){},remove(){}}, closest(){return this;}});
    return elements.get(id);
  };
  const pending = [];
  const context = vm.createContext({
    gpuState:{jobId:'17109', response:{ok:false}, receivedAt:Date.now()-20000},
    $:el, Date, _last:{user:'gwam'}, esc:String, document:{activeElement:null},
    apiFetch:() => new Promise(resolve => pending.push(resolve)),
  });
  for (const path of ['features/jobs-gpu.js', 'features/render.js']) {
    context.window = {};
    vm.runInContext(fs.readFileSync(new URL('../../apuana/dashboard/static/scripts/'+path, import.meta.url), 'utf8'), context);
  }
  return {context, pending, el};
}

test('a slow response cannot overwrite another selected job', async () => {
  const {context,pending,el} = harness();
  const rendered = [];
  context.renderGpuResult = data => rendered.push(data.job_id);
  context.fetchJobGpu('17109');
  el('gpu-job-id').value = '17110';
  context.fetchJobGpu('17110');
  pending[1]({json:async()=>({ok:true,job_id:'17110'})});
  await new Promise(resolve=>setImmediate(resolve));
  pending[0]({json:async()=>({ok:true,job_id:'17109'})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(rendered,['17110']);
});

test('timeout command details stay out of the main GPU alert', () => {
  const {context,el} = harness();
  context.renderGpuResult({ok:false,job_id:'17132',reason_code:'transport_timeout',retry_after:30,error:'secret command',stderr:'Command timed out after 12 seconds.'});
  assert.match(el('gpu-status').innerHTML,/Nova tentativa automática em 30 segundos/);
  assert.doesNotMatch(el('gpu-status').innerHTML,/secret command|ssh|srun/);
});
