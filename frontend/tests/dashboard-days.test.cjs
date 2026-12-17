const {test}=require('node:test');
const assert=require('node:assert/strict');
const {dailyBlocks,displayDimension}=require('../app.js');
const {calculationDates}=require('../app.js');
const result=(metrics,owner_rows=[])=>({business_date:'2026-10-27',data:{metrics,owner_rows}});
test('看板日汇集四指标且缺失日期不沿用旧值，日期仅使用返回的对应结果',()=>{
 const days=[{dashboard_date:'2026-10-28',results:{shortage:result([{key:'partner',rate:.1}]),timeliness:result([{key:'partner',rate:.9}]),procurement:result([{key:'partner',amount:'123.45'}]),refund:result([{key:'partner',rate:.01}])}},{dashboard_date:'2026-10-29',results:{shortage:null,timeliness:null,procurement:null,refund:null}}];
 const blocks=dailyBlocks(days,'核心指标','all');
 assert.deepEqual([...new Set(blocks.map(b=>b.metric))],['shortage','timeliness','procurement','refund']);
 assert.equal(blocks[0].rows[0].cells[0].row.rate,.1);
 assert.equal(blocks[0].rows[0].cells[1].row,null);
 assert.equal(blocks[0].rows[0].cells[0].business_date,'2026-10-27');
 assert.equal(blocks.find(b=>b.metric==='procurement').rows[0].cells[0].row.amount,'123.45');
});
test('缺品整体、P0、起批上下分板且仅集采商树，分类层级可展开到三级',()=>{
 const metrics=[{key:'partner',label:'集采商缺品率'},{key:'category:1',parent:'partner',dimension:{identity:'partner',category:'有货未上架'}},{key:'category:2',parent:'category:1',dimension:{identity:'partner',category:'未上架'}},{key:'partner_p0',p0:true},{key:'batch',rate:.6},{key:'batch_partner',parent:'batch',rate:.2},{key:'category:batch',parent:'batch_partner',label:'起批异常'},{key:'batch_partner_p0',parent:'batch_p0',p0:true},{key:'link',rate:.8}];
 const days=[{dashboard_date:'2026-10-28',results:{shortage:result(metrics)}}];
 const blocks=dailyBlocks(days,'缺品分类','all');
 assert.deepEqual(blocks.filter(b=>b.metric==='shortage').map(b=>b.kind),['overall','p0','batch']);
 assert.deepEqual(blocks[0].rows.map(r=>[r.key,r.level,r.parent]),[['partner',1,null],['category:1',2,'partner'],['category:2',3,'category:1']]);
 assert.deepEqual(blocks[2].rows.map(r=>r.key),['batch_partner','category:batch','batch_partner_p0']);
 assert.equal(blocks[2].rows[0].cells[0].row.rate,.2);
 assert.equal(dailyBlocks(days,'核心指标','only').some(b=>b.kind==='overall'&&b.metric==='shortage'),false);
 assert.equal(displayDimension({identity:'partner',category:'起批异常'}),'集采商 / 起批异常');
 assert.equal(displayDimension('partner'),'集采商');
});
test('负责人视图只生成已知SRM负责人名单，跨日期并集保留缺失格',()=>{
 const days=[{dashboard_date:'2026-10-28',results:{shortage:result([],[{identity:'partner',owner:'张三',rate:.1},{identity:'link',owner:'李四'},{identity:'partner',owner:'未匹配'}])}},{dashboard_date:'2026-10-29',results:{shortage:result([],[{identity:'partner',owner:'王五',rate:.2}])}}];
 const rows=dailyBlocks(days,'负责人','all')[0].rows;
 assert.deepEqual(rows.map(r=>r.owner),['张三','王五']);
 assert.equal(rows[0].cells[1].row,null);
 assert.equal(rows.some(r=>/集采商|全国/.test(r.label)),false);
});
test('负责人整体与P0合并同一人一行，保留独立日期值',()=>{
 const days=[{dashboard_date:'2026-10-28',results:{shortage:result([],[{identity:'partner',owner:'张三',rate:.1},{identity:'partner',owner:'张三',p0:true,rate:.3}])}}];
 const rows=dailyBlocks(days,'负责人','all')[0].rows;
 assert.equal(rows.length,1);assert.equal(rows[0].cells[0].row.rate,.1);assert.equal(rows[0].cells[0].p0.rate,.3);
 const only=dailyBlocks(days,'负责人','only')[0].rows;assert.equal(only.length,1);assert.equal(only[0].cells[0].p0.rate,.3);
});
test('核心指标保留分类树供层级筛选与箭头展开',()=>{
 const days=[{dashboard_date:'2026-10-28',results:{shortage:result([{key:'partner'},{key:'category:a',parent:'partner'},{key:'category:b',parent:'category:a'}])}}];
 assert.deepEqual(dailyBlocks(days,'核心指标','all')[0].rows.map(r=>r.level),[1,2,3]);
});
test('计算表单按看板日期派生各指标成熟业务日及D日快照观察日',()=>{
 assert.deepEqual(calculationDates('shortage','2026-10-28'),{business_date:'2026-10-27',supply_date:'2026-10-27',snapshot_date:'2026-10-28',observation_date:'2026-10-28'});
 assert.equal(calculationDates('procurement','2026-10-28').business_date,'2026-10-27');
 assert.equal(calculationDates('timeliness','2026-10-28').business_date,'2026-10-25');
 assert.equal(calculationDates('refund','2026-10-28').business_date,'2026-09-28');
});
