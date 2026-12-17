const test = require('node:test');
const assert = require('node:assert/strict');
let lan = {};
try { lan = require('../lan.js'); } catch (e) { if (e.code !== 'MODULE_NOT_FOUND') throw e; }

test('空值、真实零和未知状态不混淆', () => {
  assert.equal(typeof lan.formatRate, 'function');
  assert.equal(lan.formatRate(null), '暂无数据');
  assert.equal(lan.formatRate(''), '暂无数据');
  assert.equal(lan.formatRate(0), '0.00%');
  assert.equal(lan.formatMoney(undefined), '暂无数据');
  assert.equal(lan.formatMoney('0.00'), '¥0.00');
  assert.equal(lan.statusLabel('future-state'), '状态未知');
  assert.equal(lan.statusLabel('__proto__'), '状态未知');
});
test('真实自动任务枚举及提前业务日期均显示明确中文', () => {
  const expected = {waiting:'等待中',preparing:'准备中',queued:'排队中',running:'运行中',succeeded:'成功',failed:'失败',skipped:'已跳过',interrupted:'已中断',cancelled:'已取消',ahead:'业务日期超前'};
  for (const [status,label] of Object.entries(expected)) assert.equal(lan.statusLabel(status),label,status);
  for (const status of ['unknown','__proto__','constructor','toString']) assert.equal(lan.statusLabel(status),'状态未知',status);
});
test('ahead卡片归明确状态类并使用警示色', () => {
  assert.equal(typeof lan.metricStatusClass,'function');
  assert.equal(lan.metricStatusClass('ahead'),'ahead');
  assert.equal(lan.metricStatusClass('current'),'current');
  assert.equal(lan.metricStatusClass('__proto__'),'unknown');
  const css=require('node:fs').readFileSync(require('node:path').join(__dirname,'../lan.css'),'utf8');
  assert.match(css,/\.status\.ahead[^{}]*\{color:#915d0b;background:#fff1da\}/);
});
test('日期选项仅来自当前指标，首次默认选实际业务日，刷新保留手动全部日期', () => {
  assert.equal(typeof lan.supplierDateSelection,'function');
  const rows=[{metric:'procurement',date:'2026-11-08'},{metric:'shortage',date:'2026-11-11'},{metric:'procurement',date:'2026-11-07'}];
  assert.deepEqual(lan.supplierDateSelection(rows,'procurement','2026-11-08',undefined),{dates:['2026-11-08','2026-11-07'],selected:'2026-11-08'});
  assert.equal(lan.supplierDateSelection(rows,'procurement','2026-11-08','').selected,'');
  assert.equal(lan.supplierDateSelection(rows,'procurement','2026-11-08','2026-11-11').selected,'2026-11-08');
});
test('CSV完整转义、BOM、防公式和长编号文本保留', () => {
  assert.equal(typeof lan.toCSV, 'function');
  const csv = lan.toCSV(['名称','编号'], [['甲,乙"丙\n丁','1979125454251450407'], ['=2+3','00001'], ['+cmd','-3'], ['@sum','\t=1'], ['  =1',null]]);
  assert.ok(csv.startsWith('\ufeff'));
  assert.ok(csv.includes('"甲,乙""丙\n丁"'));
  for (const s of ["'=2+3", "'1979125454251450407", "'00001", "'+cmd", "'-3", "'@sum", "'\t=1", "'  =1"]) assert.ok(csv.includes(s), s);
  assert.ok(csv.endsWith('""'));
});
test('供应商按业务日期、指标、负责人、名称编号和P0筛选，不修改原数组', () => {
  assert.equal(typeof lan.filterSuppliers, 'function');
  const rows = [{date:'2026-11-08',metric:'procurement',owner:'张三',supplier:'甲商家',supplier_no:'001',p0:false}, {date:'2026-11-11',metric:'shortage',owner:'李四',supplier:'乙商家',supplier_no:'002',p0:true}];
  assert.deepEqual(lan.filterSuppliers(rows,{metric:'procurement',date:'2026-11-08',owner:'张三',query:'001',p0:'false'}), [rows[0]]);
  assert.deepEqual(lan.filterSuppliers(rows,{p0:'true',query:'乙'}), [rows[1]]);
  assert.equal(rows.length,2);
});
test('三万余条只分页返回当前50条，并限制页码', () => {
  assert.equal(typeof lan.paginate, 'function');
  const rows = Array.from({length:32330}, (_,i)=>i);
  const p = lan.paginate(rows, 9999, 50);
  assert.equal(p.page,647); assert.equal(p.rows.length,30); assert.equal(p.total,32330);
  assert.equal(lan.paginate([],0,50).page,1);
});
test('趋势分别选择整体、集采商及P0，保留缺失值与原分子分母', () => {
  assert.equal(typeof lan.trendRows, 'function');
  const days = [{date:'2026-11-11',metric:'shortage',revision:2,metrics:[{key:'total',p0:false,rate:.1,numerator:1,denominator:10},{key:'partner',p0:false,rate:.2},{key:'partner_p0',p0:true,rate:null}]}];
  assert.equal(lan.trendRows(days,{metric:'shortage',scope:'overall',p0:'false'})[0].numerator,1);
  assert.equal(lan.trendRows(days,{metric:'shortage',scope:'partner',p0:'true'})[0].rate,null);
  assert.equal(lan.trendRows(days,{metric:'shortage',from:'2026-11-12'}).length,0);
});
test('趋势定位保留真实天数差，跨月跨年连续，缺日与null断线', () => {
  assert.equal(typeof lan.trendPlotPoints,'function');
  const rows = ['2026-12-30','2026-12-31','2027-01-01','2027-01-03','2027-01-04','2027-01-05','2027-01-06'].map(date=>({date,metric:'shortage',rate:.1}));
  rows[4].rate=null;
  const points=lan.trendPlotPoints(rows);
  assert.equal(points.length,rows.length);
  assert.deepEqual(points.map(p=>p.connectPrevious),[false,true,true,false,false,false,true]);
  assert.equal(points[3].day-points[0].day,4);
  assert.equal(points[3].day-points[2].day,2);
  assert.equal(points[4].value,null);
  const month=lan.trendPlotPoints([{date:'2026-10-31',metric:'procurement',amount:'0'},{date:'2026-11-01',metric:'procurement',amount:'10'}]);
  assert.equal(month[1].connectPrevious,true);
  assert.equal(month[0].value,0);
});
test('月参考筛选支持负责人和名称编号', () => {
  assert.equal(typeof lan.filterAssessment,'function');
  const rows=[{supplier:'甲',supplier_no:'001',owner:'张三'},{supplier:'乙',supplier_no:'002',owner:'李四'}];
  assert.deepEqual(lan.filterAssessment(rows,{owner:'张三',query:'001'}),[rows[0]]);
});
test('接口失败保留最后成功快照并明确失败，独立状态接口可成功', async () => {
  assert.equal(typeof lan.refreshData,'function');
  const old={schema:'supply-lan-v1',metrics:{},days:[],suppliers:[],publication_version:'old'};
  const state=await lan.refreshData({snapshot:old},async url=> { if(url==='/api/view') throw Error('offline'); return {ok:true,json:async()=>({generation:'old'})}; });
  assert.equal(state.snapshot,old); assert.match(state.viewError,/失败/); assert.equal(state.publication.generation,'old');
});
test('坏协议不能覆盖成功快照，下载固定版本URL编码', async () => {
  assert.equal(typeof lan.refreshData,'function');
  const old={publication_version:'old'};
  const state=await lan.refreshData({snapshot:old},async()=>({ok:true,json:async()=>({schema:'bad'})}));
  assert.equal(state.snapshot,old); assert.match(state.viewError,/失败/);
  assert.equal(lan.downloadURL({monthly_download_available:true,publication_version:'a&b'}),'/downloads/monthly.xlsx?v=a%26b');
  assert.equal(lan.downloadURL({monthly_download_available:false}),null);
});
