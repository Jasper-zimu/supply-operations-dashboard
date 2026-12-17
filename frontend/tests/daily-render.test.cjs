/* 新布局由真实服务浏览器formal_qa.py验证。 */
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {dailyBlocks}=require('../app.js');
test('负责人跨日期保持保存归属和空日，不以今日归属补历史',()=>{
 const saved=owner=>({data:{owner_rows:[{identity:'partner',owner,p0:false,rate:.1},{identity:'partner',owner,p0:true,rate:.2}]}});
 const days=[{dashboard_date:'2026-10-26',results:{shortage:saved('甲')}},{dashboard_date:'2026-10-27',results:{}},{dashboard_date:'2026-10-28',results:{shortage:saved('乙')}}];
 const rows=dailyBlocks(days,'负责人','all').find(b=>b.metric==='shortage').rows;
 assert.equal(rows.length,2);
 assert.deepEqual(rows.find(r=>r.owner==='甲').cells.map(c=>c.row?.rate??null),[.1,null,null]);
 assert.deepEqual(rows.find(r=>r.owner==='乙').cells.map(c=>c.p0?.rate??null),[null,null,.2]);
});
