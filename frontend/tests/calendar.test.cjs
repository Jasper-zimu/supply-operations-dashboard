const {test}=require('node:test');
const assert=require('node:assert/strict');
const {addDate,monday,weekLabel,monthEnd}=require('../calendar.js');
const {capDisplayRange}=require('../calendar.js');
test('月W按周一月份编号且跨月不拆周',()=>{
 assert.equal(monday('2026-11-01'),'2026-10-26');
 assert.equal(weekLabel(monday('2026-11-01')),'10月W4');
 assert.equal(weekLabel(monday('2026-10-01')),'9月W4');
 assert.equal(addDate('2026-10-26',6),'2026-11-01');
});
test('日期计算跨年及闰月保持自然日顺序',()=>{
 assert.equal(addDate('2026-12-31',1),'2027-01-01');
 assert.equal(monthEnd('2028-02'),'2028-02-29');
 assert.equal(monthEnd('2026-02'),'2026-02-28');
});
test('日报范围不超过所选看板日，也不展示北京时间未来日期',()=>{
 assert.deepEqual(capDisplayRange({start:'2026-10-26',end:'2026-11-01'},'2026-10-28','2026-10-29'),{start:'2026-10-26',end:'2026-10-28'});
 assert.deepEqual(capDisplayRange({start:'2026-10-26',end:'2026-11-01'},'2026-11-01','2026-10-29'),{start:'2026-10-26',end:'2026-10-29'});
 assert.deepEqual(capDisplayRange({start:'2026-10-26',end:'2026-11-01'},'2026-10-29','2026-10-29'),{start:'2026-10-26',end:'2026-10-29'});
});
