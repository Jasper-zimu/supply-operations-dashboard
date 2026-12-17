const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
function load(){const c=vm.createContext({document:{addEventListener(){}},esc:x=>String(x??'').replaceAll('<','&lt;'),n:x=>String(x),todayInShanghai:()=> '2026-11-02'});vm.runInContext(fs.readFileSync(path.join(__dirname,'../finance-ui.js'),'utf8'),c);return c}
test('无正式完整罚项时不提供收款表单，不把待核定金额展示成0',()=>{
 const c=load(),html=c.financialHTML({records:[],previews:[],pending:[],notice:'全部罚项齐备后确认'});
 assert.match(html,/待核定/);assert.doesNotMatch(html,/finance-receive/);
});
test('统一应缴确认展示四项与人工依据，表单不接收可编辑应缴金额',()=>{
 const c=load(),html=c.financialConfirmationHTML({report_id:'r',supplier_no:'XNS-1',supplier_name:'甲',month:'2026-10',amount:'1001.00',core:{shortage:'1.00',timeliness:'0.00',refund:'0.00',feedback:'0.00'},manual:{fine:1000,review_id:'m'}});
 assert.match(html,/1001.00/);assert.match(html,/人工违规/);assert.match(html,/acknowledged/);assert.doesNotMatch(html,/name="amount"/);
});
test('更正确认显示原额差额新额，提交版本编号而非手填差额',()=>{
 const c=load(),html=c.financialAdjustmentHTML({kind:'adjustment',report_id:'r2',previous_report_id:'r1',receivable_id:'a',supplier_no:'XNS-1',month:'2026-10',previous_amount:'1000.00',delta:'-400.00',amount:'600.00',core:{shortage:'0',timeliness:'0',refund:'600',feedback:'0'},manual:{fine:0,review_id:'m'}});
 assert.match(html,/1000.00/);assert.match(html,/-400.00/);assert.match(html,/600.00/);assert.match(html,/不自动退款/);assert.match(html,/name="previous_report_id"/);assert.doesNotMatch(html,/name="delta"|name="amount"/);
});
