const {test}=require('node:test');
const assert=require('node:assert/strict');
const {visibleMetrics,overallMetric,percent,validDates,srmSupplierRows}=require('../app.js');
test('供应商页仅展示保存SRM合作身份的整体行，隐藏P0且不改变原结果',()=>{
 const rows=[{supplier:'甲商',owner:'甲',identity:'partner',p0:false,rate:.2},{supplier:'甲商',owner:'甲',identity:'partner',p0:true,rate:.5},{supplier:'未知商',owner:'待匹配',identity:'pending',p0:false},{supplier:'链接商',owner:'乙',identity:'link',p0:false}];
 const original=JSON.stringify(rows);
 assert.deepEqual(srmSupplierRows(rows).map(r=>r.supplier),['甲商']);
 assert.equal(srmSupplierRows(rows,'待匹配').length,0);
 assert.equal(srmSupplierRows(rows,'甲','甲商')[0].rate,.2);
 assert.equal(JSON.stringify(rows),original);
});
test('P0仅控制展示，整体始终使用保存的全国汇总',()=>{const rows=[{key:'overall',label:'整体缺品率',level:1,p0:false,numerator:1,denominator:10,rate:.1},{key:'p0',parent:'overall',level:2,p0:true},{key:'deep',parent:'p0',level:3,p0:true}];assert.equal(overallMetric(rows).rate,.1);assert.deepEqual(visibleMetrics(rows,'exclude',3,new Map()).map(x=>x.key),['overall']);assert.deepEqual(visibleMetrics(rows,'only',1,new Map()),[]);assert.deepEqual(visibleMetrics(rows,'only',1,new Map([['overall',true]])).map(x=>x.key),['p0']);});
test('单行展开可超出统一展示层级，收起会隐藏所有后代',()=>{const rows=[{key:'a',level:1},{key:'b',parent:'a',level:2},{key:'c',parent:'b',level:3},{key:'d',parent:'c',level:4}];assert.equal(visibleMetrics(rows,'all',1,new Map()).length,1);assert.equal(visibleMetrics(rows,'all',1,new Map([['a',true],['b',true],['c',true]])).length,4);assert.equal(visibleMetrics(rows,'all',3,new Map([['a',false]])).length,1);});
test('零分母空值与真实零、日期T+1校验',()=>{assert.equal(percent(null),'—');assert.equal(percent(0),'0.00%');assert.equal(validDates('2026-10-22','2026-10-23'),true);assert.equal(validDates('2026-10-22','2026-10-22'),false);assert.equal(validDates('2026-02-30','2026-03-03'),false);assert.equal(overallMetric([{label:'供应商缺品率',level:1,rate:.2}]),null);});
test('P0独立父子键支持仅P0一级逐行展开',()=>{const rows=[{key:'total',level:1,p0:false},{key:'total_p0',level:1,p0:true},{key:'web_p0',parent:'total_p0',level:2,p0:true},{key:'partner_p0',parent:'web_p0',level:3,p0:true},{key:'category_p0',parent:'partner_p0',level:4,p0:true}];const open=new Map();assert.deepEqual(visibleMetrics(rows,'only',1,open).map(x=>x.key),['total_p0']);open.set('total_p0',true);assert.deepEqual(visibleMetrics(rows,'only',1,open).map(x=>x.key),['total_p0','web_p0']);open.set('web_p0',true);open.set('partner_p0',true);assert.equal(visibleMetrics(rows,'only',1,open).length,4);});
const {srmDailyMetrics,srmOwnerRows,supplierMatches,selectSavedVersion}=require('../app.js');
test('日指标从集采商重设树根，分类不带全国网采及其他渠道',()=>{
 const rows=[{key:'total',level:1},{key:'web',parent:'total',level:2},{key:'partner',parent:'web',level:3},{key:'link',parent:'web',level:3},{key:'category:a',parent:'partner',level:4},{key:'category:b',parent:'category:a',level:5},{key:'partner_p0',parent:'web_p0',p0:true,level:3}];
 const original=JSON.stringify(rows);
 assert.deepEqual(srmDailyMetrics(rows,'核心指标').map(r=>[r.key,r.level,r.parent]),[['partner',1,null],['partner_p0',1,null]]);
 assert.deepEqual(srmDailyMetrics(rows,'缺品分类').map(r=>r.key),['partner','category:a','category:b','partner_p0']);
 assert.equal(srmDailyMetrics(rows,'缺品分类')[2].level,3);assert.equal(JSON.stringify(rows),original);
});
test('负责人仅集采商真实姓名一行，整体与P0分别保留计数，未知不冒充姓名',()=>{
 const rows=[{identity:'partner',owner:'甲',p0:false,numerator:2,denominator:8},{identity:'partner',owner:'甲',p0:true,numerator:1,denominator:3},{identity:'link',owner:'乙'},{identity:'partner',owner:'未匹配'}];
 const result=srmOwnerRows(rows);assert.equal(result.length,1);assert.equal(result[0].owner,'甲');assert.equal(result[0].overall.denominator,8);assert.equal(result[0].p0.denominator,3);
});
test('供应商搜索支持中文和业务编号，不能用店铺字段替代供应商名',()=>{
 const row={supplier:'上海甲商',supplier_code:'A001',shop:'错误店铺'};assert.ok(supplierMatches(row,'甲商'));assert.ok(supplierMatches(row,'a001'));assert.equal(supplierMatches(row,'错误店铺'),false);
});
test('版本仅选择该日期有效明确版本，失效显式回退，原版默认可读',()=>{
 const rows=[{id:'a',business_date:'2026-10-22',revision:1},{id:'b',business_date:'2026-10-22',revision:2}];
 assert.deepEqual(selectSavedVersion(rows,'2026-10-22','b'),{version:'b',invalid:false});assert.deepEqual(selectSavedVersion(rows,'2026-10-22','bad'),{version:'',invalid:true});assert.deepEqual(selectSavedVersion(rows,'2026-10-22',''),{version:'',invalid:false});
});
test('供应商业务编号supplier_no可搜索',()=>{assert.ok(supplierMatches({supplier:'甲',supplier_no:'SRM008'},'srm008'));});

test('订单整体指标键不误选集采商子项',()=>{for(const key of ['timeliness','procurement','refund'])assert.equal(overallMetric([{key:'partner',p0:false},{key,p0:false}]).key,key);});

test('采购P0金额保持独立树根，整体不受三态筛选改变',()=>{const rows=[{key:'procurement',p0:false,amount:'12345.67'},{key:'partner',parent:'procurement',p0:false,amount:'10000.00'},{key:'procurement_p0',p0:true,amount:'2345.67'},{key:'partner_p0',parent:'procurement_p0',p0:true,amount:'2000.00'}];const daily=srmDailyMetrics(rows,'核心指标');assert.deepEqual(visibleMetrics(daily,'only',1,new Map()).map(r=>r.key),['partner_p0']);assert.equal(overallMetric(rows).amount,'12345.67');assert.deepEqual(visibleMetrics(daily,'exclude',1,new Map()).map(r=>r.key),['partner']);});
