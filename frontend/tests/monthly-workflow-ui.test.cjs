const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const file=path.join(__dirname,'../monthly-workflow-ui.js');
function fixture(month='2026-10',changes={}){return {month,busy:false,enabled:true,steps:[{key:'roster7',label:'七日正式名单',status:'waiting_date',message:'等待真实读取',observation_date:'2026-11-07',updated_at:null},{key:'payment',label:'独立支付窗口',status:'needs_review',message:'请核对来源范围',observation_date:'2026-11-03',updated_at:'2026-11-02 10:00'}],neutral:{completed_days:17,expected_days:31,status:'running',current_day:'2026-10-18',message:'已复用保存事实',error:null},comparison_available:false,notice:'仅准备候选',...changes}}
function load(extra={}){const handlers={},slot={isConnected:true,innerHTML:''},context=vm.createContext({document:{addEventListener:(kind,fn)=>handlers[kind]=fn},s:{page:'assessment',assessmentMonth:'2026-10'},$:id=>id==='#monthly-workflow-status'?slot:null,esc:x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),setTimeout:()=>1,clearTimeout(){},...extra});if(fs.existsSync(file))vm.runInContext(fs.readFileSync(file,'utf8'),context);return {context,handlers,slot}}
test('真实日进度及观察日可见，缺失进度保持待核查且人工阻塞不冒充完成',()=>{
 const {context:c}=load();assert.equal(typeof c.monthlyWorkflowContent,'function');
 let html=c.monthlyWorkflowContent(fixture());assert.match(html,/17\s*\/\s*31/);assert.match(html,/2026-10-18/);assert.match(html,/2026-11-07/);assert.match(html,/待人工核查/);assert.match(html,/请核对来源范围/);assert.doesNotMatch(html,/data-month-workflow-export|<input/);
 html=c.monthlyWorkflowContent(fixture('2026-10',{neutral:{status:'waiting_source'},steps:[{label:'来源',status:'failed',message:'<失败>'}]}));assert.match(html,/待核查/);assert.doesNotMatch(html,/0\s*\/\s*0/);assert.match(html,/&lt;失败>/);
});
test('运行期间禁止重复准备，对比仅在真实结果可用时导出',()=>{
 const {context:c}=load();assert.equal(typeof c.monthlyWorkflowContent,'function');
 assert.match(c.monthlyWorkflowContent(fixture('2026-10',{busy:true})),/data-month-workflow-run[^>]*disabled/);
 assert.match(c.monthlyWorkflowContent(fixture('2026-10',{comparison_available:true})),/data-month-workflow-export/);
});
test('跨月及同月迟到查询不能覆盖较新的真实状态',async()=>{
 const pending=[],{context:c,slot}=load({json:()=>new Promise(resolve=>pending.push(resolve))});assert.equal(typeof c.refreshMonthlyWorkflow,'function');
 const october=c.refreshMonthlyWorkflow();c.s.assessmentMonth='2026-11';const old=c.refreshMonthlyWorkflow(),latest=c.refreshMonthlyWorkflow();pending[2](fixture('2026-11',{notice:'十一月新结果'}));await latest;const html=slot.innerHTML;
 pending[1](fixture('2026-11',{notice:'十一月旧结果'}));await old;pending[0](fixture());await october;assert.equal(slot.innerHTML,html);assert.match(html,/十一月新结果/);
});
test('准备按钮只提交选中月份且防止连点，不允许携带观察日或名单',async()=>{
 const calls=[];let finish;const {context:c,handlers,slot}=load({json:async()=>fixture(),post:(url,body)=>{calls.push([url,JSON.parse(JSON.stringify(body))]);return new Promise(resolve=>finish=resolve)}});assert.equal(typeof c.refreshMonthlyWorkflow,'function');await c.refreshMonthlyWorkflow();
 const b={disabled:false,isConnected:true,hasAttribute:name=>name==='data-month-workflow-run'},e={target:{closest:()=>b}};const first=handlers.click(e),again=handlers.click(e);await again;assert.deepEqual(calls,[['/api/monthly-workflow/run',{month:'2026-10'}]]);
 c.s.assessmentMonth='2026-11';const before=slot.innerHTML;finish(fixture('2026-10',{busy:true}));await first;assert.equal(slot.innerHTML,before);
});
test('对比导出请求使用真实选中月份',async()=>{
 const calls=[],{context:c,handlers}=load({json:async()=>fixture('2026-10',{comparison_available:true}),api:async url=>{calls.push(url);return 'blob'},blobDownload:async(data,name)=>calls.push([data,name])});assert.equal(typeof c.refreshMonthlyWorkflow,'function');await c.refreshMonthlyWorkflow();
 await handlers.click({target:{closest:()=>({disabled:false,isConnected:true,hasAttribute:name=>name==='data-month-workflow-export'})}});assert.equal(calls[0],'/api/monthly-workflow/comparison/export?month=2026-10');assert.match(calls[1][1],/2026-10.*xlsx$/);
});
test('提交失败保留错误供核查并释放准备按钮，暂停时不提交',async()=>{
 const {context:c,handlers,slot}=load({json:async()=>fixture(),post:async()=>{throw new Error('来源目录暂不可读')}});await c.refreshMonthlyWorkflow();
 const e={target:{closest:()=>({disabled:false,isConnected:true,hasAttribute:name=>name==='data-month-workflow-run'})}};await handlers.click(e);assert.match(slot.innerHTML,/来源目录暂不可读/);assert.doesNotMatch(slot.innerHTML,/data-month-workflow-run[^>]*disabled/);
 c.json=async()=>fixture('2026-10',{enabled:false});await c.refreshMonthlyWorkflow();await handlers.click(e);assert.match(slot.innerHTML,/自动准备已暂停/);assert.doesNotMatch(slot.innerHTML,/来源目录暂不可读/);
});
test('中立事实保留后端真实中文状态，不把完成或失败统一显示待核查',()=>{
 const {context:c}=load();for(const status of ['中立事实已齐，待正式月度名单','准备失败，已完成事实保留','中立事实准备中'])assert.match(c.monthlyWorkflowContent(fixture('2026-10',{neutral:{completed_days:31,expected_days:31,status}})),new RegExp(status));
 assert.doesNotMatch(c.monthlyWorkflowContent(fixture('2026-10',{neutral:{status:'unknown_backend_state'}})),/unknown_backend_state/);
});
test('快速准备没有被轮询捕获忙状态时，成功提交仍刷新当前月报告与来源',async()=>{
 let reports=0,sources=0;const {context:c,handlers}=load({json:async()=>fixture(),post:async()=>fixture(),refreshMonthlyReports:async()=>reports++,refreshAssessmentSources:async()=>sources++});await c.refreshMonthlyWorkflow();
 await handlers.click({target:{closest:()=>({isConnected:true,hasAttribute:name=>name==='data-month-workflow-run'})}});assert.equal(reports,1);assert.equal(sources,1);
});
test('自动快速汇合候选版本变化后刷新月报告，未变版本不重复刷新',async()=>{
 let reports=0,sources=0,version='旧候选';const {context:c}=load({json:async()=>fixture('2026-10',{steps:[{key:'candidate',label:'月候选',status:'completed',updated_at:version}]}),refreshMonthlyReports:async()=>reports++,refreshAssessmentSources:async()=>sources++});
 await c.refreshMonthlyWorkflow();version='新候选';await c.refreshMonthlyWorkflow();await c.refreshMonthlyWorkflow();assert.equal(reports,1);assert.equal(sources,1);
});
