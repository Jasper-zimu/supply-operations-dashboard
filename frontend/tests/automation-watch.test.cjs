const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
test('自动结果请求返回时重新检查输入焦点，保留未保存输入且下次仍能刷新',async()=>{
 let focused=false,finish,reloads=0;
 const context=vm.createContext({document:{hidden:false,activeElement:{matches:()=>focused},addEventListener(){}},setInterval(){},s:{status:{results:[{id:'old'}]},autoFollowLatest:false},loading:false,$:()=>({children:[]}),json:()=>new Promise(r=>finish=r),reloadData:async()=>reloads++});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../automation-ui.js'),'utf8'),context);
 const pending=context.watchSavedResults();focused=true;finish({results:[{id:'new'}]});await pending;
 assert.equal(reloads,0);assert.equal(context.s.status.results[0].id,'old');
 focused=false;const next=context.watchSavedResults();finish({results:[{id:'new'}]});await next;assert.equal(reloads,1);
});
