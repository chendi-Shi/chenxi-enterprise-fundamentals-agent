const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag='div') { this.tag = tag; this.children = []; this.value = ''; this._text = ''; this.classList = {toggle(){},add(){},remove(){}}; }
  set textContent(text) { this._text = String(text); this.children = []; }
  get textContent() { return this._text + this.children.map(item=>item.textContent ?? String(item)).join('\n'); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this._text=''; this.children=items; }
  addEventListener() {}
  querySelectorAll() { return []; }
  focus() {}
}
function app() {
  const elements = new Map();
  const document = {getElementById(id) { if (!elements.has(id)) elements.set(id,new Element()); return elements.get(id); },
    createElement:tag=>new Element(tag), createTextNode:text=>({textContent:text}), querySelectorAll:()=>[], addEventListener(){}};
  const context = vm.createContext({document,window:{addEventListener(){}},console,Intl,Date,AbortController,setTimeout,clearTimeout,
    fetch(){throw Error('Rendering must not send HTTP');}});
  let source = fs.readFileSync(require.resolve('../java-gateway/src/main/resources/static/app.js'),'utf8');
  source=source.replace(/\}\)\(\);\s*$/, 'globalThis.probe={assessmentView,renderReportBody,renderExperiment};})();');
  vm.runInContext(source,context);
  return {...context.probe, elements};
}

test('failed assessment is prominent before finance and does not render failed observations',()=>{
  const {renderReportBody}=app(), target=new Element();
  renderReportBody(target,{status:'needs_review',finance:{metrics:[]},assessment:{status:'failed',
    observations:[{explanation:'MUST_NOT_RENDER'}],diagnostics:{attempts:[{attempt:1,stage:'http',http_status:429,code:'provider_http_error',outcome:'rejected'}]}}});
  assert.match(target.children[0].textContent,/定性模型解读失败/);
  assert.match(target.textContent,/HTTP 429.*provider_http_error/);
  assert.doesNotMatch(target.textContent,/MUST_NOT_RENDER/);
  assert.match(target.textContent,/不能将待审状态或工具调用成功视为业务可用/);
});

test('empty, unavailable and old unrecorded assessment statuses remain distinct',()=>{
  const {assessmentView,renderReportBody}=app();
  for (const [report,label] of [[{assessment:{status:'available',observations:[]}},'模型返回空观察'],
    [{assessment:{status:'unavailable'}},'未取得模型解读'],[{},'解读状态未记录']]) {
    assert.equal(assessmentView(report).content,false);
    assert.equal(assessmentView(report).label,label);
    const target=new Element();renderReportBody(target,report);
    assert.match(target.textContent,/历史报告未记录逐题回答结构/);
  }
});

test('question-answer rejection shows its specific stage instead of unknown status',()=>{
  const {renderReportBody}=app(), target=new Element();
  renderReportBody(target,{assessment:{status:'failed',observations:[],diagnostics:{attempts:[
    {attempt:2,stage:'question_answer',http_status:200,code:'QUESTION_ANSWER_FACET_MISSING',outcome:'rejected'}]}}});
  assert.match(target.textContent,/本题回答结构未通过校验/);
  assert.match(target.textContent,/QUESTION_ANSWER_FACET_MISSING/);
  assert.doesNotMatch(target.textContent,/未识别状态/);
});

test('genuine evidence-limited answer is visible without claiming nonempty model observations',()=>{
  const {renderReportBody}=app(), target=new Element();
  renderReportBody(target,{assessment:{status:'available',observations:[]},question_answer:{version:'question-answer/1',
    status:'evidence_limited',structure_coverage:'full',sections:[{label:'现金流与回款质量',supported_conclusions:[],
      cannot_determine:[{label:'回款质量仍待核验'}],needed_evidence:[{label:'应收账龄'}],financial_support:[]} ]}});
  assert.match(target.textContent,/模型返回空观察/);
  assert.match(target.textContent,/回答明确保留证据不足/);
  assert.match(target.textContent,/回款质量仍待核验/);
  assert.match(target.textContent,/结构覆盖不代表证据充分、结论真实或已通过业务验收/);
});

test('experiment shows flow and interpretation counts separately; missing counters are not zero',()=>{
  const {renderExperiment,elements}=app();
  renderExperiment({experiment:{name:'Synthetic test',mode:'paired'},stats:{groups:{baseline:{samples:4,waiting_review:4,
    assessment_failed:2,assessment_available:2,assessment_with_content:1,assessment_empty:1}}},samples:[]});
  const target=elements.get('experiment-detail');
  function all(element) { return [element,...element.children.flatMap(item=>item.children?all(item):[])]; }
  const rows=all(target).filter(item=>item.tag==='tr');
  assert.equal(rows.find(row=>row.children[0]?.textContent==='待审校（流程状态）').children[1].textContent,'4');
  assert.equal(rows.find(row=>row.children[0]?.textContent==='模型解读失败').children[1].textContent,'2');
  assert.equal(rows.find(row=>row.children[0]?.textContent==='有模型解读内容（未人审）').children[1].textContent,'1');
  assert.equal(rows.find(row=>row.children[0]?.textContent==='未取得模型解读').children[1].textContent,'—');
});
