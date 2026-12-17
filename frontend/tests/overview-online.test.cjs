const test=require('node:test'),assert=require('node:assert/strict');
const lan=require('../lan.js');
test('主页分别投影集采商与网采链接，不读取地采总率',()=>{
 const metrics=[{key:'total',rate:.9},{key:'web',rate:.3},{key:'partner',rate:.1},{key:'link',rate:null,denominator:0},{key:'pending',rate:.2,denominator:10},{key:'local',rate:.99},{key:'batch',rate:.4}];
 const s={days:[{metric:'shortage',dashboard_date:'2026-11-18',date:'2026-11-17',metrics}]};
 const cards=lan.onlineOverviewCards(s,'2026-11-18');
 assert.equal(cards[0].label,'集采商缺品率');assert.equal(cards[0].overall.rate,.1);
 assert.equal(cards[1].label,'网采链接缺品率');assert.equal(cards[1].overall.rate,.2);
 assert.equal(cards.length,6);
 const series=lan.onlineOverviewSeries(s.days,'2026-11');
 assert.equal(series.partner_shortage[0].rate,.1);assert.equal(series.link_shortage[0].rate,.2);
});
test('主页采购总额包含地采，地采金额缺失时保留总额并暂停占比',()=>{
 const r=lan.onlineProcurementStructure([{key:'procurement',amount:'100'},{key:'web',amount:'80'},{key:'partner',amount:'60'},{key:'link',amount:'5'},{key:'pending',amount:'15'},{key:'local',amount:null}]);
 assert.equal(r.total,100);assert.equal(r.valid,false);assert.equal(r.parts.length,3);
 assert.deepEqual(r.parts.map(p=>p.ratio),[null,null,null]);
});
test('网采金额缺失保留已保存采购总额，但不计算三类占比',()=>{
 const r=lan.onlineProcurementStructure([{key:'procurement',amount:'100'},{key:'web',amount:null},{key:'partner',amount:'60'},{key:'link',amount:'40'},{key:'pending',amount:'0'}]);
 assert.equal(r.total,100);assert.equal(r.valid,false);
});
