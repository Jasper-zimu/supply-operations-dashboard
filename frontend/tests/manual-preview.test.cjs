const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
test('人工预览按表单属性识别，迟到响应不能覆盖已改变的核定事实',async()=>{
 const events={},button={disabled:false,isConnected:true},message={textContent:'',isConnected:true};let finish;
 const context=vm.createContext({document:{addEventListener:(n,fn)=>events[n]??=fn},FormData:class{constructor(f){return new Map(Object.entries(f.values))}},$:id=>id==='#manual-message'?message:button,json:()=>{},post:()=>new Promise(r=>finish=r),painted:0});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../manual-ui.js'),'utf8'),context);vm.runInContext('paintManualPreview=()=>painted++',context);
 const form={id:{constructor:{name:'HTMLInputElement'}},getAttribute:()=> 'manual-form',reportValidity:()=>true,querySelector:()=>button,values:{case_no:'a'},elements:{acknowledged:{checked:true}}};
 const pending=events.submit({target:form,preventDefault(){}});vm.runInContext('manualGeneration++',context);finish({data:{}});await pending;
 assert.equal(context.painted,0);assert.equal(button.disabled,false);assert.match(message.textContent,/已改变/);
});
