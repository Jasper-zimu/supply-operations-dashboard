/* 已保存月报告及候选；已齐指标核准与应缴、积分各自明确确认。 */
'use strict';
const monthlyCache=new Map();let monthlyApprovalBusy=false,monthlyReadGeneration=0;
function monthlyCachedRows(month){const data=monthlyCache.get(month);return data?.reports?.length?data.reports.map(r=>({key:'month:'+r.payload.supplier_no,no:r.payload.supplier_no,name:r.payload.supplier_name||r.payload.supplier_no,report:r})):null}
function monthlyAssessmentRow(r){
 const p=r.report?.payload,m=p?.metrics,f=p?.fines;
 const percentage=key=>!m?.[key]?.complete?'待生成':m[key].rate==null?'—':(Number(m[key].rate)*100).toFixed(2)+'%';
 const amount=value=>value==null?'待核定':n(value)+' 元';
 return `<tr><td class="suppliername"><strong>${esc(r.name)}</strong><small>${esc(r.no)}</small></td><td>${percentage('shortage')}</td><td class="finecol">${amount(f?.shortage)}</td><td>${percentage('timeliness')}</td><td class="finecol">${amount(f?.timeliness)}</td><td>${percentage('refund')}</td><td class="finecol">${amount(f?.refund)}</td><td>${p?.month_feedback?.score==null?'待导入':esc(p.month_feedback.score)}</td><td class="finecol">${amount(f?.feedback)}</td><td>${m?.procurement?.complete?n(m.procurement.amount)+' 元':'待生成'}</td><td class="totalfine">${amount(f?.total)}</td><td><span class="badge neutral">${esc(p?.status||'待月报 / 核定')}</span></td><td>${r.preview?'未核准候选':`<div class="tools"><button data-assessment-detail="${esc(r.key)}">依据</button><button data-payment="${esc(r.key)}">缴纳明细</button></div>`}</td></tr>`;
}
async function refreshMonthlyReports(){
 const month=s.assessmentMonth,slot=$('#assessment-source-status');if(!slot)return;const generation=++monthlyReadGeneration;
 try{const data=await json('/api/monthly-reports?month='+encodeURIComponent(month));if(generation!==monthlyReadGeneration||!slot.isConnected||s.assessmentMonth!==month)return;monthlyCache.set(month,data);
  const has=data.reports.length>0;const put=(id,value)=>{const el=$(id);if(el)el.textContent=value};
  put('#month-report-status',data.status);put('#month-report-badge',has?data.status:'独立月度结果 · 待生成');put('#month-fines-total',data.total_fines==null?'待核定':n(data.total_fines)+' 元');
  const cash=data.financial_totals;put('#month-payments',cash?n(cash.paid)+' / '+n(cash.unpaid)+' 元':'— / —');put('#month-payments-note',cash?`按已确认应缴${cash.count}家汇总${Number(cash.overpaid)>0?'；多缴'+n(cash.overpaid)+'元待人工处理':''}`:'应缴确认后汇总缴纳情况');
  put('#month-roster-label',has?'正式月报主体':'参考名录');put('#month-row-notice',has?'指标与对应罚款按已核准版本展示；未齐项目保持待生成、待导入或待核定，不用0替代。总罚款包含人工已核定违约金，全部罚项齐备后另行确认应缴。':'当前为日结果参考名录，尚无已核准月报告；各指标与罚款仍待独立月计算及核准，缺项不作为0元。');
  const notice=$('#month-report-notice');if(notice&&has)notice.textContent='当前展示已核准独立月报告；缺项继续保留待生成 / 待导入 / 待核定。全部罚项齐备后才统一确认应缴；积分另等完整周成熟。';
  const rows=monthlyRoster();s.assessmentPage=Math.max(0,Math.min(s.assessmentPage,Math.ceil(rows.length/12)-1));refreshAssessmentSearch();
 }catch(e){if(generation!==monthlyReadGeneration||!slot.isConnected||s.assessmentMonth!==month)return;const status=$('#month-report-status');if(status)status.textContent='月报告读取失败：'+e.message}
}
function monthlyApprovalForm(candidate){return candidate.approval_available?`<form id="monthly-approval-form"><input type="hidden" name="candidate_id" value="${esc(candidate.id)}"><div class="paymentfields"><label>业务核准人<input name="reviewer" required></label><label>核准依据<input name="evidence" required></label></div><p><label><input type="checkbox" name="acknowledged" required> 核准本候选全部${candidate.data.supplier_rows.length}家已齐指标，缺项继续保留，不自动确认应缴或积分入账</label></p><button type="submit">保存核准月报告版本</button><p role="status"></p></form>`:'<p class="notice">当前候选已核准、尚未到观察日或没有可核准指标；不能提前发布。</p>'}
async function openMonthlyCandidates(){
 const month=s.assessmentMonth;modal(`<h3>${esc(month)}月候选与核准</h3><div id="monthly-versions">正在读取已保存版本…</div>`);const slot=$('#monthly-versions');
 try{const data=await json('/api/monthly-reports?month='+encodeURIComponent(month));if(!slot.isConnected)return;slot.innerHTML=`<p>计划观察日 ${esc(data.due_date)}；仅核准独立月计算器生成的候选，查询不重跑原始数据。</p>${data.candidates.length?`<div class="tablewrap"><table><thead><tr><th>保存时间 / 版本</th><th>供应商数</th><th>状态</th><th>操作</th></tr></thead><tbody>${data.candidates.map(c=>`<tr><td>${esc(c.created_at)}<small>${esc(c.id.slice(0,12))}</small></td><td>${c.supplier_count}</td><td>${c.approved?'已核准':c.approval_available?'待业务复核':'待来源或观察日'}</td><td><button data-month-candidate="${esc(c.id)}">查看候选与依据</button></td></tr>`).join('')}</tbody></table></div>`:'<div class="notice">暂无已保存独立月候选；等待约定观察来源和七日名单，不用日报或示例数据替代。</div>'}`;}catch(e){if(slot.isConnected)slot.textContent='读取失败：'+e.message}
}
async function openMonthlyCandidate(id){
 modal('<h3>月候选复核</h3><div id="monthly-candidate-view">正在读取保存内容…</div>');const slot=$('#monthly-candidate-view');
 try{const c=await json('/api/monthly-reports/candidates/'+encodeURIComponent(id));if(!slot.isConnected)return;const d=c.data;
  slot.innerHTML=`<p>${esc(c.month)} · ${d.supplier_rows.length}家 · 版本 ${esc(id.slice(0,12))}</p><div class="notice">${esc(d.notice)}</div><p><button data-month-candidate-export="${esc(id)}" data-month="${esc(c.month)}">导出本候选全部明细</button></p><div class="tablewrap"><table><thead><tr>${['供应商 / 编号','缺品率','罚款','准时率','罚款','商责率','罚款','整月分','周负反馈罚款','采购净额','总罚款','状态','依据'].map(t=>`<th>${t}</th>`).join('')}</tr></thead><tbody>${d.supplier_rows.slice(0,100).map(p=>monthlyAssessmentRow({name:p.supplier_name,no:p.supplier_no,key:'candidate:'+p.supplier_no,preview:true,report:{id:c.id,payload:{...p,status:'未核准候选'}}})).join('')}</tbody></table></div><p class="subnote">预览前100家；导出含本候选全部主体及保存字段。当前缺评分自然周：${[...new Set(d.supplier_rows.flatMap(r=>r.missing_feedback_weeks))].map(esc).join('、')||'无'}。</p><details><summary>查看来源版本</summary><p>${d.source_versions.map(esc).join('<br>')}</p><p>名单 ${esc(d.cohort.path)} · ${esc(d.cohort.sha256)}</p></details>${monthlyApprovalForm(c)}`;
 }catch(e){if(slot.isConnected)slot.textContent='读取失败：'+e.message}
}
function openSavedMonthlyReport(report){const p=report.payload;modal(`<h3>${esc(p.supplier_name||p.supplier_no)} · 月报告依据</h3><p>${esc(p.month)} · ${esc(p.status)} · 版本 ${esc(report.id)}</p><p>业务核准人 ${esc(p.approved_by)} · 依据 ${esc(p.approval_evidence)}</p><div class="tablewrap"><table class="monthly-basis-table"><thead><tr><th>指标</th><th>分子</th><th>分母 / 净额</th><th>来源状态</th></tr></thead><tbody>${Object.entries(p.metrics).map(([key,v])=>`<tr><td>${esc(names[key])}</td><td>${esc(v.numerator??'—')}</td><td>${esc(v.denominator??v.amount??'—')}</td><td>${esc(v.status)}</td></tr>`).join('')}</tbody></table></div><p>人工违规罚款 ${p.fines.manual==null?'待核对':n(p.fines.manual)+'元'}；完整月外部分 ${esc(p.month_feedback.status)}。</p><p>仍待评分周：${p.missing_feedback_weeks.map(esc).join('、')||'无'}</p><details><summary>来源、前版本与完整保存字段</summary><pre>${esc(JSON.stringify(p,null,2))}</pre></details><p class="subnote">报告核准不直接生成应缴或积分。更正留新报告，已确认应缴需另行确认差额。</p>`)}
document.addEventListener('click',async e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.hasAttribute('data-month-candidates')){await openMonthlyCandidates();return}
 if(b.dataset.monthCandidate){await openMonthlyCandidate(b.dataset.monthCandidate);return}
 if(b.hasAttribute('data-month-report-export')||b.dataset.monthCandidateExport){b.disabled=true;try{const params=new URLSearchParams({month:b.dataset.month||s.assessmentMonth});if(b.dataset.monthCandidateExport)params.set('candidate_id',b.dataset.monthCandidateExport);else params.set('query',s.assessmentQuery||'');await blobDownload(await api('/api/monthly-reports/export?'+params),'月度指标与罚款_'+params.get('month')+'.xlsx')}catch(e){modal('<h3>月报告导出未完成</h3><p>'+esc(e.message)+'</p>')}finally{if(b.isConnected)b.disabled=false}}
});
document.addEventListener('submit',async e=>{
 const f=e.target;if(f.getAttribute('id')!=='monthly-approval-form')return;e.preventDefault();if(monthlyApprovalBusy||!f.reportValidity())return;
 const button=f.querySelector('button[type="submit"]'),body=Object.fromEntries(new FormData(f));body.acknowledged=!!f.elements.acknowledged.checked;monthlyApprovalBusy=true;button.disabled=true;
 try{await post('/api/monthly-reports/approve',body);if(f.isConnected){modal('<h3>月报告已核准保存</h3><p>已齐指标保存为正式版本，缺项继续待来源；未执行应缴确认、收款或积分入账。</p>');await refreshMonthlyReports();await refreshAssessmentSources()}}catch(e){if(f.isConnected)f.querySelector('[role="status"]').textContent='未核准：'+e.message}finally{monthlyApprovalBusy=false;if(button.isConnected)button.disabled=false}
});

function openMonthlyExport(){modal(`<h3>导出月度指标与罚款</h3><p>考核月份 ${esc(s.assessmentMonth)}；供应商筛选：${esc(s.assessmentQuery||'全部')}。导出全部命中主体，不限于当前分页。</p><p>包含已核准指标与对应罚款、来源及核准依据、全部已保存报告字段。缺项保留空值，候选须在‘月候选与核准’中单独导出。</p><button data-month-report-export>导出当前月份及筛选结果</button>`) }
