const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const {overallMetric,percent}=require('../app.js');
test('本机主页月图仅绘制两渠道缺品率，不引入地采缺品率',()=>{
 const source=fs.readFileSync(require.resolve('../dashboard.js'),'utf8'),functions=source.slice(source.indexOf('function overviewName'),source.indexOf('function applyFocus'));
 const context={s:{month:'2026-11'},DAYS:[{dashboard_date:'2026-11-18'}],colors:{partner_shortage:'#000',link_shortage:'#111'},names:{shortage:'缺品率'},overallMetric,percent,rows:()=>[{key:'partner',rate:.1},{key:'link',rate:.2},{key:'total',rate:.99}]};
 vm.createContext(context);vm.runInContext(functions,context);
 const html=vm.runInContext('chart()',context);
 assert.match(html,/集采商缺品率 10.00%/);assert.match(html,/网采链接缺品率 20.00%/);assert.doesNotMatch(html,/99.00%/);
});
test('本机采购结构缺失金额保持待计算且暂停占比条',()=>{
 const source=fs.readFileSync(require.resolve('../dashboard.js'),'utf8'),functions=source.slice(source.indexOf('function overviewName'),source.indexOf('function applyFocus'));
 const records=[{key:'web',amount:null},{key:'partner',amount:'60'},{key:'link',amount:null}];
 const context={s:{month:'2026-11'},DAYS:[],colors:{},names:{},overallMetric,percent,rows:(_,m)=>m==='procurement'?records:[],day:()=>({}),result:()=>null,n:String,value:()=>'',sources:()=>'',procurementStructure:r=>[{r:r[1],label:'集采商'},{r:r[2],label:'网采链接'}]};
 vm.createContext(context);vm.runInContext(functions,context);
 let html=vm.runInContext('overview()',context);assert.match(html,/<div class="big">待计算/);assert.doesNotMatch(html,/class="stack"/);
 records[0].amount='60';html=vm.runInContext('overview()',context);assert.doesNotMatch(html,/class="stack"/);assert.match(html,/网采链接<\/td><td>待计算/);
});

test('本机主页当日结果先显示，月趋势读取失败仍保留采购金额', async () => {
 const source = fs.readFileSync(require.resolve('../dashboard.js'), 'utf8');
 const functions = source.slice(source.indexOf('async function reloadData'), source.indexOf('async function pollJob'));
 const day = '2026-11-20';
 const today = {dashboard_date: day, results: {procurement: {revision: 2}}};
 const requested = [];
 let failTrend;
 const trend = new Promise((_, reject) => { failTrend = reject; });
 const context = {
  s: {page: 'overview', date: day, month: '2026-11', metric: 'procurement'},
  DAYS: [], requestSequence: 0, loading: false, loadError: '', URLSearchParams,
  selectedRange: () => ({start: '2026-11-14', end: day}),
  monthEnd: () => '2026-11-30',
  day: () => context.DAYS.find(row => row.dashboard_date === day),
  render: () => {},
  json: path => {
   requested.push(path);
   return path.includes('start=2026-11-01') ? trend : Promise.resolve([today]);
  },
 };
 vm.createContext(context);
 vm.runInContext(functions, context);
 const pending = vm.runInContext('reloadData()', context);
 await new Promise(resolve => setImmediate(resolve));
 assert.equal(requested[0], '/api/presentation-days?start=2026-11-20&end=2026-11-20');
 assert.equal(context.s.result?.revision, 2);
 assert.equal(context.loading, false);
 failTrend(new Error('月趋势读取超时'));
 await pending;
 assert.equal(context.s.result.revision, 2);
 assert.equal(context.DAYS.length, 1);
});
