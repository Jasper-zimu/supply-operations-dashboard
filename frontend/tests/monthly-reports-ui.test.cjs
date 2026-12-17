const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
function load(){const c=vm.createContext({document:{addEventListener(){}},esc:x=>String(x??'').replaceAll('<','&lt;'),n:x=>Number(x).toLocaleString('en-US')});vm.runInContext(fs.readFileSync(path.join(__dirname,'../monthly-ui.js'),'utf8'),c);return c}
test('月表区分真实0、无业务空比例及待来源；罚款紧邻指标',()=>{
 const c=load(),r={key:'month:XNS-1',name:'甲',no:'XNS-1',report:{id:'r',payload:{metrics:{shortage:{complete:true,rate:0},timeliness:{complete:false,rate:null},refund:{complete:true,rate:null},procurement:{complete:true,amount:'0'}},fines:{shortage:'0.00',timeliness:null,refund:'0.00',feedback:null,total:null},month_feedback:{score:null},status:'部分指标核准'}}};
 const html=c.monthlyAssessmentRow(r);assert.match(html,/0.00%/);assert.match(html,/待生成/);assert.match(html,/—/);assert.match(html,/待核定/);assert.match(html,/month:XNS-1/);
});
test('月候选核准要求确认已齐指标，不提供手填率或金额',()=>{
 const c=load(),html=c.monthlyApprovalForm({id:'candidate',approval_available:true,data:{supplier_rows:[{}]}});
 assert.match(html,/acknowledged/);assert.match(html,/candidate_id/);assert.doesNotMatch(html,/name="amount"|name="rate"/);
});
test('核准后新响应先返回时，迟到旧响应不能把正式月表退回参考名录',async()=>{
 const completions=[],slot={isConnected:true},fields={};
 const c=vm.createContext({document:{addEventListener(){}},s:{assessmentMonth:'2026-10',assessmentPage:0},$:id=>id==='#assessment-source-status'?slot:(fields[id]??={textContent:''}),json:()=>new Promise(resolve=>completions.push(resolve)),monthlyRoster:()=>[],refreshAssessmentSearch(){},n:x=>String(x)});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../monthly-ui.js'),'utf8'),c);
 const old=c.refreshMonthlyReports(),latest=c.refreshMonthlyReports();
 completions[1]({reports:[{id:'new'}],status:'已核准月指标',total_fines:'1'});await latest;
 completions[0]({reports:[],status:'待核准',total_fines:null});await old;
 assert.equal(vm.runInContext("monthlyCache.get('2026-10').reports.length",c),1);
 assert.equal(fields['#month-report-status'].textContent,'已核准月指标');
});
