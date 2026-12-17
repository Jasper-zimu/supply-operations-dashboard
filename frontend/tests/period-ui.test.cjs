const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
function context(extra={}){
 const c=vm.createContext({document:{addEventListener(){}},URLSearchParams,
  s:{date:'2026-10-30'},todayInShanghai:()=> '2026-10-30',monday:()=> '2026-10-19',addDate:()=> '2026-10-23',
  esc:x=>String(x??'').replaceAll('<','&lt;'),n:x=>String(x),names:{shortage:'缺品率'},...extra});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../period-ui.js'),'utf8'),c);return c;
}
test('周期切换后迟到响应不能覆盖当前结果',async()=>{
 let finish;const slot={isConnected:true,innerHTML:''},exportButton={disabled:false};
 const fields={'#period-kind':{value:'week'},'#period-start':{value:'2026-10-05'},'#period-asof':{value:'2026-10-30'},'#period-export':exportButton,'#period-results':slot};
 const c=context({$:id=>fields[id],json:()=>new Promise(r=>finish=r)});
 vm.runInContext('paintPeriod=()=>{painted++};let painted=0',c);
 const pending=vm.runInContext('loadPeriod()',c);vm.runInContext('periodGeneration++',c);finish({metrics:{}});await pending;
 assert.equal(vm.runInContext('painted',c),0);assert.equal(exportButton.disabled,true);
});
test('月内累计请求不夹带自然周参数',()=>{
 const fields={'#period-kind':{value:'mtd'},'#period-summary-month':{value:'2026-10'},'#period-asof':{value:'2026-10-30'}};
 const c=context({$:id=>fields[id]});
 assert.deepEqual(JSON.parse(vm.runInContext('JSON.stringify(periodQuery())',c)),{kind:'mtd',month:'2026-10',as_of:'2026-10-30'});
});
test('不完整周期显示缺日，零分母不伪装为0%',()=>{
 const c=context();
 assert.match(c.periodMetricTable('shortage',{status:'待日数据',business_start:'2026-10-05',business_end:'2026-10-11',available_days:1,expected_days:7,missing_days:['2026-10-06'],rows:[]}),/2026-10-06/);
 const html=c.periodMetricTable('shortage',{status:'已齐备',business_start:'2026-10-05',business_end:'2026-10-11',available_days:7,expected_days:7,missing_days:[],rows:[{label:'集采商',rate:null,numerator:'0',denominator:'0',complete:true}]});
 assert.ok(!html.includes('0.00%'));assert.match(html,/—/);
});
