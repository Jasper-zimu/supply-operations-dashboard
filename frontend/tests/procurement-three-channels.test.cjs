const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const lan=require('../lan.js'),{overallMetric,percent}=require('../app.js');
const amounts=[{key:'procurement',amount:'100'},{key:'web',amount:'80'},{key:'partner',amount:'60'},{key:'link',amount:'5'},{key:'pending',amount:'15'},{key:'local',amount:'20'}];

test('采购总额包含地采，三类合计闭合且pending只计入网采链接一次',()=>{
 const result=lan.onlineProcurementStructure(amounts);
 assert.equal(result.total,100);assert.equal(result.valid,true);
 assert.deepEqual(result.parts.map(p=>[p.label,p.amount,p.ratio]),[['集采商',60,.6],['网采链接',20,.2],['地采',20,.2]]);
 const card=lan.onlineOverviewCards({days:[{metric:'procurement',date:'2026-11-17',metrics:amounts}]},'2026-11-18').find(c=>c.key==='procurement');
 assert.equal(card.overall.amount,'100');
});
test('地采缺失不能当成零，实际零金额可以正常参与三类对账',()=>{
 const missing=lan.onlineProcurementStructure(amounts.filter(r=>r.key!=='local'));
 assert.equal(missing.valid,false);assert.equal(missing.parts.find(p=>p.label==='地采').amount,null);
 const zero=lan.onlineProcurementStructure(amounts.map(r=>r.key==='local'?{...r,amount:'0'}:r.key==='procurement'?{...r,amount:'80'}:r));
 assert.equal(zero.valid,true);assert.equal(zero.parts[2].amount,0);
});
test('日趋势只给采购增加地采，其他指标不生成地采行',()=>{
 const days=[{metric:'procurement',date:'2026-11-17',metrics:amounts},{metric:'shortage',date:'2026-11-17',metrics:[{key:'local',rate:.9}]}];
 const tree=lan.dailyDisplayTree(lan.dailyMatrix(days));
 const local=tree.rows.filter(r=>r.identity==='local');
 assert.equal(local.length,2);assert.ok(local.every(r=>r.metric==='procurement'));
 assert.equal(local.find(r=>!r.p0).cells['2026-11-18'].amount,'20');
});
function localContext(records){
 const source=fs.readFileSync(require.resolve('../dashboard.js'),'utf8');
 const functions=source.slice(source.indexOf('function overviewName'),source.indexOf('function applyFocus'));
 const structure=source.slice(source.indexOf('function procurementStructure('),source.indexOf('\n',source.indexOf('function procurementStructure(')));
 const context={s:{month:'2026-11',dailyScope:'all',p0:'exclude'},DAYS:[],colors:{},names:{},overallMetric,percent,rows:()=>records,day:()=>({}),result:()=>null,n:String,value:(r)=>r?.amount||'',sources:()=>''};
 vm.createContext(context);vm.runInContext(functions+'\n'+structure,context);return context;
}
test('本机采购卡和结构采用合计，三类金额逐一显示',()=>{
 // 本机展示接口已把pending合并到link，这里验证不会二次合并。
 const records=amounts.filter(r=>r.key!=='pending').map(r=>r.key==='link'?{...r,amount:'20'}:r);
 const context=localContext(records),parts=vm.runInContext('procurementStructure(rows())',context);
 assert.deepEqual(Array.from(parts,p=>p.label),['集采商','网采链接','地采']);
 assert.equal(vm.runInContext("overviewPoint({},'procurement').amount",context),'100');
 const html=vm.runInContext('overview()',context);
 assert.match(html,/<div class="big">100 /);assert.equal((html.match(/<span title=/g)||[]).length,3);
 assert.match(html,/地采<\/td><td>20 元/);
});
test('采购分类说明中的缺失地采金额保持待计算',()=>{
 const records=amounts.map(r=>r.key==='local'?{...r,amount:null}:r),context=localContext(records);
 const source=fs.readFileSync(require.resolve('../dashboard.js'),'utf8');
 const start=source.indexOf('function pendingHelp(');let html;
 context.n=v=>Number(v).toLocaleString('zh-CN');context.modal=v=>{html=v;};
 vm.runInContext(source.slice(start,source.indexOf('\n',start)),context);
 vm.runInContext('pendingHelp()',context);assert.match(html,/<td>地采<\/td><td>待计算<\/td>/);
});
