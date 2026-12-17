const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
test('评分预览返回时核对草稿代次，更换文件后不能确认旧文件',async()=>{
 const events={},slots={},button={disabled:false};let finish;
 const context=vm.createContext({URLSearchParams,document:{addEventListener:(name,fn)=>events[name]??=fn},$:id=>slots[id]??=( {textContent:'',innerHTML:''}),json:()=>new Promise(r=>finish=r)});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../feedback-ui.js'),'utf8'),context);
 vm.runInContext("paintFeedbackPreview=()=>{};feedbackDraft={start:'2026-10-01',end:'2026-10-11',kind:'period',file:{name:'old.xlsx'}}",context);
 const f={id:'feedback-form',reportValidity:()=>true,querySelector:()=>button,isConnected:true,elements:{start:{value:'2026-10-01'},end:{value:'2026-10-11'},kind:{value:'period'}}};
 const pending=events.submit({target:f,preventDefault(){}});
 events.change({target:{form:f,name:'file',files:[{name:'new.xlsx'}]}});
 finish({filename:'old.xlsx',preview_id:'old-preview'});await pending;
 assert.equal(vm.runInContext('feedbackDraft.file.name',context),'new.xlsx');
 assert.equal(vm.runInContext('feedbackPreview',context),null);
 assert.equal(button.disabled,false);
});
test('确认保存期间切页后恢复当前表单按钮',async()=>{
 const events={},newSubmit={disabled:true};let finish;
 const context=vm.createContext({document:{addEventListener:(name,fn)=>events[name]??=fn},$:id=>id==='#feedback-form'?{querySelector:()=>newSubmit}:null,post:()=>new Promise(r=>finish=r)});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../feedback-ui.js'),'utf8'),context);
 vm.runInContext("paintFeedbackPreview=()=>{};refreshFeedback=async()=>{};feedbackPreview={preview_id:'preview'}",context);
 const button={disabled:false,hasAttribute:n=>n==='data-feedback-commit',dataset:{},isConnected:false};
 const pending=events.click({target:{closest:()=>button}});finish({revision:1});await pending;
 assert.equal(vm.runInContext('feedbackWorking',context),false);
 assert.equal(newSubmit.disabled,false);
});
