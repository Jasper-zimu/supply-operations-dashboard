const {test}=require('node:test');
const assert=require('node:assert/strict');
const {overallMetric,percent}=require('../app.js');
test('总览用整体保存指标，不以集采子项代替全国数值',()=>{
 const rows=[{key:'partner',p0:false,rate:.07},{key:'total',p0:false,rate:.2395},{key:'total_p0',p0:true,rate:.5}];
 assert.equal(overallMetric(rows).rate,.2395);assert.equal(percent(overallMetric(rows).rate),'23.95%');
 assert.equal(overallMetric([{key:'partner',rate:.1}]),null);
});
