/* 人工核定事实与候选；所有扣分、金额和归集月份均由服务器派生。 */
'use strict';
let manualDraft={},manualPreview=null,manualGeneration=0,manualWorking=false,manualEvents=[],manualNotice='';
const manualKinds={price:'违规涨价',shelf_life:'保质期违规'};
function manualPanel(){
 const d=manualDraft,field=(key,label,type='text')=>`<label>${label}<input name="${key}" type="${type}" value="${esc(d[key]||'')}"${['case_no','supplier_no'].includes(key)&&d.corrects?' readonly':''}${type==='date'?` max="${todayInShanghai()}"`:''} required></label>`;
 return `<section class="panel" id="manual-panel"><div class="panelhead"><h2>人工违规核定记录</h2><button data-manual-export>导出本月记录与历史</button></div><p class="subnote">两类分别按自然年计次，2026年10月1日起算。每类前两次扣10分，第3次起每次扣20分，各1000元/次；归核定月份。核定事实不直接积分入账。</p><form id="manual-form"><div class="paymentfields">${field('case_no','唯一核定事件编号')}${field('supplier_no','供应商业务编号（XNS编号）')}<label>违规类型<select name="kind"${d.corrects?' disabled':''}>${Object.entries(manualKinds).map(([k,v])=>`<option value="${k}"${(d.kind||'price')===k?' selected':''}>${v}</option>`).join('')}</select></label>${field('occurred_date','发生日期','date')}${field('confirmed_date','核定日期','date')}${field('confirmed_by','核定人')}${field('evidence_ref','核定依据（审批记录或凭据引用）')}${field('description','已核定事实说明')}${d.corrects?field('change_reason','更正理由'):''}</div><p><label><input name="acknowledged" type="checkbox"${d.acknowledged?' checked':''} required> 我确认录入的是已有核定依据的违规事实</label></p><div class="tools"><button type="submit"${manualWorking?' disabled':''}>核验供应商并预览${d.corrects?'更正':''}</button><button type="button" data-manual-reset>新建 / 清空表单</button></div></form><p id="manual-message" role="status">${esc(manualNotice)}</p></section><section class="panel"><div class="panelhead"><h2>${esc(s.assessmentMonth)}人工违规资料核对</h2><button data-manual-refresh>刷新记录</button></div><div id="manual-summary">正在读取…</div><div id="manual-events"></div></section>`;
}
function paintManualPreview(p){
 manualPreview=p;const d=p.data,c=p.candidate;
 modal(`<h3>${d.status==='void'?'撤销核定预览':'人工违规核定预览'}</h3><p>${esc(d.supplier_name)} · ${esc(d.supplier_no)} · ${esc(manualKinds[d.kind])}</p><p>事件 ${esc(d.case_no)} · 发生日${esc(d.occurred_date)} · 核定日${esc(d.confirmed_date)} · 归集${esc(d.month)}</p><p>核定人 ${esc(d.confirmed_by)} · 依据 ${esc(d.evidence_ref)}</p>${c?`<div class="notice">本年本类第${c.ordinal}次 · 扣分候选${c.points}分 · 已核定违约金1000元<br>正式月报仍需核对全部来源，不在此直接变动年度余额。</div>`:`<div class="notice">将撤销当前有效核定，保留旧版和撤销依据；相关月份需重新核对。已结算月报不自动改写。</div><p>${esc(d.change_reason)}</p>`}<p>${esc(p.notice)}</p><button data-manual-commit>确认保存此核定版本</button><p id="manual-preview-message" role="status"></p>`);
}
async function refreshManual(){
 const slot=$('#manual-summary'),table=$('#manual-events'),month=s.assessmentMonth;if(!slot)return;
 try{
  const [r,events]=await Promise.all([json('/api/manual-violations/summary?month='+encodeURIComponent(month)),json('/api/manual-violations')]);
  if(!slot.isConnected||month!==s.assessmentMonth)return;manualEvents=events;
  slot.innerHTML=`<div class="notice"><strong>${esc(r.status)}</strong> · 当前有效核定${r.records.length}条<br>人工违规违约金小计：${r.fine===null?'待核对':n(r.fine)+'元'} · 扣分小计：${r.points===null?'待核对':r.points+'分'}<br>明细候选：${n(r.fine_candidate)}元 / ${r.points_candidate}分；人工资料未完整核对时不作为最终小计。总罚款还需四项指标核定金额齐备。红线无违规确认：${r.redline_clear?'本月已确认':'待确认，不自动记0'}。</div><form id="manual-review-form"><div class="paymentfields"><label>月度复核人<input name="reviewer" required></label><label>完整性核对依据<input name="evidence" required></label></div><p><label><input name="acknowledged" type="checkbox" required> 我确认本月人工违规资料已全部核对，含无记录主体</label></p><p><label><input name="redline_clear" type="checkbox"> 我已另行核对，本月无红线违规（仅确认本月）</label></p><button type="submit"${r.review_available?'':' disabled'}>保存本月完整性核对</button>${r.review_available?'':'<p class="subnote">月份尚未结束，暂不能声明整月资料齐全。</p>'}<p id="manual-review-message" role="status"></p></form>`;
  const heads=new Map();for(const e of events)if(!heads.has(e.case_key))heads.set(e.case_key,e.id);
  const rows=events.filter(e=>e.data.month===month);
  table.innerHTML=`<div class="tablewrap feedback-detail-table"><table><thead><tr><th>事件 / 供应商</th><th>类型 / 状态</th><th>核定日 / 版本</th><th>核定人 / 依据</th><th>操作</th></tr></thead><tbody>${rows.slice(0,100).map(e=>{const d=e.data,active=heads.get(e.case_key)===e.id;return `<tr><td>${esc(d.case_no)}<small>${esc(d.supplier_name)} / ${esc(d.supplier_no)}</small></td><td>${esc(manualKinds[d.kind])}<small>${d.status==='void'?'已撤销':active?'当前有效核定':'历史版本'}</small></td><td>${esc(d.confirmed_date)}<small>R${e.revision}</small></td><td>${esc(d.confirmed_by)}<small>${esc(d.evidence_ref)}</small></td><td>${active&&d.status==='confirmed'?`<div class="tools"><button data-manual-edit="${e.id}">更正</button><button data-manual-void="${e.id}">撤销核定</button></div>`:'保留历史'}</td></tr>`}).join('')||'<tr><td colspan="5" class="empty">本月尚无已保存事件；未核对时不能据此认定无违规。</td></tr>'}</tbody></table></div><p class="subnote">显示前100个修订，导出保留本月全部有效核定及更正撤销历史。改变事件编号、供应商或类型时，应撤销原事件后按新事件核定，保留关联依据。</p>`;
 }catch(e){if(slot.isConnected)slot.textContent='读取失败：'+e.message}
}
function saveManualDraft(form){const values=Object.fromEntries(new FormData(form));manualDraft={...manualDraft,...values,acknowledged:!!form.elements.acknowledged?.checked}}
document.addEventListener('input',e=>{if(e.target.form?.id==='manual-form'){saveManualDraft(e.target.form);manualGeneration++;manualPreview=null}});
document.addEventListener('change',e=>{if(e.target.form?.id==='manual-form'){saveManualDraft(e.target.form);manualGeneration++;manualPreview=null}});
document.addEventListener('submit',async e=>{
 const f=e.target,formId=f.getAttribute('id');if(!['manual-form','manual-review-form','manual-void-form'].includes(formId))return;e.preventDefault();if(manualWorking||!f.reportValidity())return;
 const button=f.querySelector('button[type="submit"]'),generation=manualGeneration;manualWorking=true;button.disabled=true;
 const message=$('#manual-message');if(formId==='manual-form'&&message)message.textContent='正在只读核验供应商并生成预览…';
 try{
  if(formId==='manual-form'){saveManualDraft(f);const p=await post('/api/manual-violations/preview',manualDraft);if(generation!==manualGeneration){if(message.isConnected)message.textContent='表单已改变，请重新预览。';return}paintManualPreview(p);if(message.isConnected)message.textContent='预览通过，尚未保存。'}
  else if(formId==='manual-void-form'){const v=Object.fromEntries(new FormData(f));paintManualPreview(await post('/api/manual-violations/void-preview',v))}
  else{const values=Object.fromEntries(new FormData(f));values.acknowledged=!!f.elements.acknowledged.checked;values.redline_clear=!!f.elements.redline_clear?.checked;await post('/api/manual-violations/review',{...values,month:s.assessmentMonth});await refreshManual();await refreshAssessmentSources()}
 }catch(err){const msg=f.querySelector('[role="status"]')||message;if(msg)msg.textContent='未保存：'+err.message}
 finally{manualWorking=false;if(button.isConnected)button.disabled=false;const current=$('#manual-form button[type="submit"]');if(current)current.disabled=false}
});
document.addEventListener('click',async e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.hasAttribute('data-manual-reset')){if(manualWorking)return;manualDraft={};manualGeneration++;manualPreview=null;manualNotice='';render();return}
 if(b.dataset.manualEdit){if(manualWorking)return;const v=manualEvents.find(r=>r.id===b.dataset.manualEdit);if(!v)return;const d=v.data;manualDraft=Object.fromEntries(['case_no','supplier_no','kind','occurred_date','confirmed_date','confirmed_by','evidence_ref','description'].map(k=>[k,d[k]]));manualDraft.corrects=v.id;manualDraft.acknowledged=false;manualGeneration++;manualPreview=null;render();$('#manual-form')?.scrollIntoView({block:'center'});return}
 if(b.dataset.manualVoid){if(manualWorking)return;modal(`<h3>撤销人工违规核定</h3><form id="manual-void-form"><input type="hidden" name="id" value="${esc(b.dataset.manualVoid)}"><div class="paymentfields"><label>撤销理由<input name="reason" required></label><label>撤销核定人<input name="reviewer" required></label><label>撤销核定依据<input name="evidence" required></label></div><p>保留原版，相关核对快照将失效；不自动调整已结算历史。</p><button type="submit">预览撤销</button><p role="status"></p></form>`);return}
 if(!['data-manual-commit','data-manual-export','data-manual-refresh'].some(k=>b.hasAttribute(k)))return;
 b.disabled=true;let owns=false;
 try{
  if(b.hasAttribute('data-manual-commit')){if(manualWorking||!manualPreview)return;manualWorking=true;owns=true;const r=await post('/api/manual-violations/commit',{preview_id:manualPreview.preview_id});manualDraft={};manualPreview=null;manualNotice='已保存核定修订R'+r.revision+'，未执行积分入账。';manualGeneration++;$('#modal').innerHTML='';render()}
  else if(b.hasAttribute('data-manual-export'))await blobDownload(await api('/api/manual-violations/export?month='+encodeURIComponent(s.assessmentMonth)),'人工违规核定及历史_'+s.assessmentMonth+'.xlsx');
  else await refreshManual();
 }catch(err){const msg=$('#manual-preview-message')||$('#manual-message');if(msg)msg.textContent='操作未完成：'+err.message}
 finally{if(owns)manualWorking=false;if(b.isConnected)b.disabled=false;const current=$('#manual-form button[type="submit"]');if(current&&!manualWorking)current.disabled=false}
});
