/* 月来源准备只读取服务端实际状态；业务核准、应缴及积分仍由各自入口确认。 */
'use strict';
let monthlyWorkflowState=null,monthlyWorkflowGeneration=0,monthlyWorkflowTimer;
const monthlyWorkflowSubmitting=new Set();
function monthlyWorkflowStatusName(status){return ({waiting_date:'等待观察日',waiting_source:'等待来源',needs_review:'待人工核查',ready:'来源已就绪',running:'正在处理',failed:'失败，待重试',completed:'已完成',queued:'等待计算',interrupted:'已中断',waiting:'等待来源'})[status]||(/[\u4e00-\u9fff]/.test(String(status||''))?String(status):'待核查')}
function monthlyWorkflowPanel(){return `<section class="panel" id="monthly-workflow-panel"><div class="panelhead"><h2>月任务来源与准备进度</h2></div><div id="monthly-workflow-status" role="status" aria-live="polite">正在核对所选月份的实际来源及计算进度…</div></section>`}
function monthlyWorkflowContent(data){
 const steps=Array.isArray(data.steps)?data.steps:[],neutral=data.neutral||{};
 const days=value=>Number.isInteger(value)&&value>=0?String(value):'待核查';
 const busy=data.busy||monthlyWorkflowSubmitting.has(data.month),retry=steps.some(step=>['failed','interrupted'].includes(step.status))||['failed','interrupted'].includes(neutral.status);
 const attention=steps.filter(step=>step.status==='needs_review');
 return `<div class="notice">${esc(data.notice||'仅准备独立月候选，来源未齐保持等待。')}</div><p><strong>${esc(data.month)}</strong> · ${data.enabled?'自动准备已启用':'自动准备已暂停'}${busy?' · 正在准备':''}</p><div class="tools"><button data-month-workflow-refresh>刷新状态</button><button data-month-workflow-run${busy||!data.enabled?' disabled':''}>${retry?'重试准备':'检查来源并准备候选'}</button>${data.comparison_available?'<button data-month-workflow-export>导出七日 / 十日差异</button>':''}</div>${!data.enabled?'<p class="subnote">请在“数据与导入”启用自动更新后准备来源。</p>':''}<p class="subnote">中立事实：${days(neutral.completed_days)} / ${days(neutral.expected_days)} 天 · ${esc(monthlyWorkflowStatusName(neutral.status))}${neutral.current_day?' · 当前业务日 '+esc(neutral.current_day):''}。${esc(neutral.message||'')}${neutral.error?' · '+esc(neutral.error):''}</p>${attention.length?`<div class="notice"><strong>需要人工处理</strong><ul>${attention.map(step=>`<li>${esc(step.label)}：${esc(step.message||'请核对实际来源及主体关系')}</li>`).join('')}</ul></div>`:''}<div class="tablewrap"><table><thead><tr><th>步骤</th><th>状态</th><th>约定观察日期</th><th>实际进度 / 原因</th><th>最近更新</th></tr></thead><tbody>${steps.map(step=>`<tr><td>${esc(step.label||step.key)}</td><td>${esc(monthlyWorkflowStatusName(step.status))}</td><td>${esc(step.observation_date||'不适用')}</td><td>${esc(step.message||'待核查')}</td><td>${esc(step.updated_at||'尚无记录')}</td></tr>`).join('')||'<tr><td colspan="5" class="empty">尚无已保存步骤；等待实际来源核对。</td></tr>'}</tbody></table></div><p class="subnote">观察日期由固定来源规则确定，实际读取记录以来源为准。暂停或关机期间不运行，缺失正式快照须核查；准备候选后仍需业务核准，应缴、收款及积分分别确认。</p>`;
}
function monthlyWorkflowCurrent(slot,month){return !!slot?.isConnected&&s.page==='assessment'&&s.assessmentMonth===month&&$('#monthly-workflow-status')===slot}
function refreshMonthlyWorkflowReports(slot,month){if(!monthlyWorkflowCurrent(slot,month))return;if(typeof refreshMonthlyReports==='function')refreshMonthlyReports();if(typeof refreshAssessmentSources==='function')refreshAssessmentSources()}
async function refreshMonthlyWorkflow(){
 clearTimeout(monthlyWorkflowTimer);const slot=$('#monthly-workflow-status'),month=s.assessmentMonth,generation=++monthlyWorkflowGeneration;if(!monthlyWorkflowCurrent(slot,month))return;
 try{const data=await json('/api/monthly-workflow?month='+encodeURIComponent(month));if(generation!==monthlyWorkflowGeneration||!monthlyWorkflowCurrent(slot,month)||data.month!==month)return;const previous=monthlyWorkflowState,finished=previous?.month===month&&previous.busy&&!data.busy;
  const candidate=data.steps?.find(step=>step.key==='candidate'),oldCandidate=previous?.steps?.find(step=>step.key==='candidate');
  const newCandidate=previous?.month===month&&candidate?.status==='completed'&&candidate.updated_at&&(candidate.updated_at!==oldCandidate?.updated_at||oldCandidate?.status!=='completed');
  monthlyWorkflowState=data;slot.innerHTML=monthlyWorkflowContent(data);if(finished||newCandidate)refreshMonthlyWorkflowReports(slot,month);
 }catch(e){if(generation===monthlyWorkflowGeneration&&monthlyWorkflowCurrent(slot,month))slot.innerHTML=`<p>月任务状态读取失败：${esc(e.message)}</p><button data-month-workflow-refresh>重新读取状态</button>`}
 finally{if(generation===monthlyWorkflowGeneration&&monthlyWorkflowCurrent(slot,month))monthlyWorkflowTimer=setTimeout(refreshMonthlyWorkflow,3000)}
}
document.addEventListener('click',async e=>{
 const button=e.target.closest('button');if(!button)return;
 if(button.hasAttribute('data-month-workflow-refresh')){await refreshMonthlyWorkflow();return}
 const run=button.hasAttribute('data-month-workflow-run'),download=button.hasAttribute('data-month-workflow-export');if(!run&&!download)return;
 const month=s.assessmentMonth,slot=$('#monthly-workflow-status'),data=monthlyWorkflowState;if(!monthlyWorkflowCurrent(slot,month)||data?.month!==month)return;
 if(run&&(!data.enabled||data.busy||monthlyWorkflowSubmitting.has(month))||download&&!data.comparison_available)return;
 let failure='';button.disabled=true;if(run){monthlyWorkflowSubmitting.add(month);++monthlyWorkflowGeneration;clearTimeout(monthlyWorkflowTimer);slot.innerHTML=monthlyWorkflowContent(data)}
 try{if(run){await post('/api/monthly-workflow/run',{month});refreshMonthlyWorkflowReports(slot,month)}else await blobDownload(await api('/api/monthly-workflow/comparison/export?month='+encodeURIComponent(month)),'七日十日差异_'+month+'.xlsx')}
 catch(error){failure=`<p role="alert">${run?'来源准备未提交':'对比导出未完成'}：${esc(error.message)}</p>`}
 finally{if(run)monthlyWorkflowSubmitting.delete(month);else if(button.isConnected)button.disabled=false;if(monthlyWorkflowCurrent(slot,month)){if(failure){slot.innerHTML=monthlyWorkflowContent(monthlyWorkflowState)+failure;clearTimeout(monthlyWorkflowTimer);monthlyWorkflowTimer=setTimeout(refreshMonthlyWorkflow,3000)}else if(run)await refreshMonthlyWorkflow()}}
});
