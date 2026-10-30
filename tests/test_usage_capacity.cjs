const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function fixture({subject=20,tenant=20,missing=false,slots}={}) {
  const usage={day_utc:'2026-10-30',usage:{subject:{research:12,model_attempts:57,source_bytes:0},tenant:{research:12}},
    limits:{subject_research_daily:30,tenant_research_daily:100,subject_model_attempts_daily:100,subject_source_bytes:1048576}};
  if (!missing) usage.outstanding={subject:{count:subject,limit:20,remaining:Math.max(0,20-subject)},
    tenant:{count:tenant,limit:100,remaining:Math.max(0,100-tenant)},available_slots:slots??Math.min(Math.max(0,20-subject),Math.max(0,100-tenant))};
  return usage;
}

function app(usage, serverCapacityDenied=false) {
  const elements=new Map(), calls=[];
  class Element {
    constructor(){this.value='';this.files=[];this.events={};this.textContent='';this.disabled=false;this.classList={toggle(){},add(){},remove(){}};}
    addEventListener(event,fn){this.events[event]=fn;}
    querySelectorAll(){return [];}
    append(){} replaceChildren(){} focus(){}
  }
  const document={getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id);},
    createElement(){return new Element();},querySelectorAll(){return [];},addEventListener(){}};
  const context=vm.createContext({document,window:{addEventListener(){}},console,Intl,Date,AbortController,setTimeout,clearTimeout,
    async fetch(path,options){calls.push({path,method:options.method});
      if(serverCapacityDenied) return {ok:false,status:429,headers:{get(){return null;}},async json(){return {error:'User outstanding task limit reached (20)'};}};
      assert.equal(options.method,'GET','Full capacity must not send a write');
      assert.equal(path,'/api/usage');return {ok:true,status:200,headers:{get(){return null;}},async json(){return usage;}};}});
  let source=fs.readFileSync(require.resolve('../java-gateway/src/main/resources/static/app.js'),'utf8');
  source=source.replace(/\}\)\(\);\s*$/, 'token="synthetic-test-token";session={};experiments=[{id:"pair",mode:"paired"}];globalThis.probe={usageSummary,outstandingCapacity,requireSubmissionCapacity,api};})();');
  vm.runInContext(source,context);
  document.getElementById('research-experiment').value='pair';
  return {...context.probe,elements,calls};
}

test('daily headroom never claims a new pair fits at a full review backlog',()=>{
  const usage=fixture(), probe=app(usage), text=probe.usageSummary(usage);
  assert.match(text,/日额度余量 18/);assert.match(text,/本人未结任务 20\/20/);
  assert.match(text,/当前可容纳 0/);assert.doesNotMatch(text,/还可新建 18/);
  assert.throws(()=>probe.requireSubmissionCapacity(usage,2),/本次未提交/);
});
test('pair and single requests respect both subject and tenant capacity',()=>{
  const probe=app(fixture());
  probe.requireSubmissionCapacity(fixture({subject:18}),2);
  probe.requireSubmissionCapacity(fixture({subject:19}),1);
  assert.throws(()=>probe.requireSubmissionCapacity(fixture({subject:19}),2),/需要 2/);
  assert.throws(()=>probe.requireSubmissionCapacity(fixture({subject:0,tenant:100}),1),/当前只有 0/);
});
test('unknown or inconsistent capacity is never fabricated as zero or accepted',()=>{
  const probe=app(fixture());
  for(const usage of [fixture({missing:true}),fixture({slots:2})]) {
    assert.equal(probe.outstandingCapacity(usage),null);
    assert.match(probe.usageSummary(usage),/未取得/);
    assert.throws(()=>probe.requireSubmissionCapacity(usage,2),/未取得有效/);
  }
});
test('actual submit handler refreshes capacity and sends zero POST at the limit',async()=>{
  const probe=app(fixture());
  probe.elements.get('research').events.submit({preventDefault(){}});
  for(let i=0;i<20 && probe.elements.get('submit').disabled;i++) await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(probe.calls,[{path:'/api/usage',method:'GET'}]);
  assert.match(probe.elements.get('notice').textContent,/未结任务容量不足/);
  assert.equal(probe.elements.get('submit').disabled,false);
});
test('a stale-capacity server rejection is not described as a temporary rate limit',async()=>{
  const probe=app(fixture({subject:18}),true);
  await assert.rejects(probe.api('/runs','POST',{}),error=>/未结任务已达 20/.test(error.message) && !/稍后手动重试|过于频繁/.test(error.message));
  assert.equal(probe.calls.length,1,'No automatic write retry');
});
