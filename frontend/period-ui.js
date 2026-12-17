/* 周期汇总只读取已登记原日贡献，与日数据日期筛选、独立月考核分开。 */
'use strict';
let periodGeneration=0,periodLoadedQuery=null;
function periodQuery(){
 const kind=$('#period-kind').value,as_of=$('#period-asof').value;
 return kind==='week'?{kind,start:$('#period-start').value,as_of}:{kind,month:$('#period-summary-month').value,as_of};
}
function openPeriods(){
 periodGeneration++;periodLoadedQuery=null;
 const asof=s.date<=todayInShanghai()?s.date:todayInShanghai(),start=addDate(monday(asof),-7);
 modal(`<h3>业务周期汇总</h3><p class="subnote">按业务日期查看原日贡献累计，周与月内累计保留原日身份和负责人。正式月报另行计算。</p><div class="period-controls"><label>周期<select id="period-kind"><option value="week">完整自然周</option><option value="mtd">月内累计（MTD）</option></select></label><label id="period-start-field">业务周起始日（周一）<input id="period-start" type="date" value="${start}" max="${todayInShanghai()}"></label><label id="period-summary-month-field" hidden>业务月份<input id="period-summary-month" type="month" value="${asof.slice(0,7)}" max="${todayInShanghai().slice(0,7)}"></label><label>观察日期<input id="period-asof" type="date" value="${asof}" max="${todayInShanghai()}"></label></div><div class="tools period-actions"><button data-period-refresh>读取新增日贡献</button><button id="period-export" data-period-export disabled>导出周期全表与来源</button></div><p id="period-message" role="status"></p><div id="period-results"></div>`);
 loadPeriod();
}
function periodMetricTable(metric,body){
 const range=body.business_end?`${body.business_start} 至 ${body.business_end}`:'尚无成熟业务日';
 const missing=body.missing_days.length?`<p class="subnote">缺少业务日：${body.missing_days.map(esc).join('、')}</p>`:'';
 const content=body.rows.length?`<div class="tablewrap"><table class="period-table"><thead><tr><th>指标范围</th><th>累计值</th><th>累计依据</th><th>与上一自然周比较</th></tr></thead><tbody>${body.rows.map(r=>{
  const val=!r.complete?esc(r.status):metric==='procurement'?(r.amount==null?'—':n(r.amount)+' 元'):(r.rate==null?'—':(Number(r.rate)*100).toFixed(2)+'%');
  const basis=metric==='procurement'?'原日净金额累加':r.numerator==null||r.denominator==null?'待原日字段':`${n(r.numerator)} / ${n(r.denominator)}`;
  const c=r.comparison,change=c?.value==null?esc(c?.status||'—'):`${Number(c.value)>0?'+':''}${n(c.value)}${c.unit==='百分点'?' 个百分点':'%'}`;
  return `<tr><td>${esc(r.label||r.key)}${r.p0?'<small>P0</small>':''}</td><td>${val}</td><td>${basis}</td><td>${change}</td></tr>`;
 }).join('')}</tbody></table></div>`:`<p class="period-empty">${esc(body.status)}${body.status==='待成熟'?' · 最后业务日成熟日期 '+esc(body.maturity_date):''}</p>`;
 return `<section class="period-metric"><div class="panelhead"><h3>${esc(names[metric]||metric)}</h3><span class="badge neutral">${esc(body.status)}</span></div><p class="subnote">业务日期 ${range} · 已保存 ${body.available_days} / ${body.expected_days} 天</p>${missing}${content}</section>`;
}
function paintPeriod(report,slot){
 const sources=Object.entries(report.metrics).flatMap(([metric,body])=>body.contributions.map(c=>`<tr><td>${esc(names[metric])}</td><td>${c.business_date}</td><td>${c.observation_date}</td><td>R${c.revision}<small>${esc(c.result_id)}</small></td><td>${esc(c.result_kind||'')}<small>${esc(c.mapping_notice||'')}</small></td></tr>`)).join('');
 slot.innerHTML=`<div class="notice"><strong>${esc(report.label)}</strong> · 观察日期 ${esc(report.as_of)}<br>${esc(report.notice)}</div>${Object.entries(report.metrics).map(([metric,body])=>periodMetricTable(metric,body)).join('')}<details class="period-sources"><summary>查看锁定的每日贡献与版本</summary><div class="tablewrap"><table><thead><tr><th>指标</th><th>业务日期</th><th>观察日期</th><th>保存版本 / 编号</th><th>来源性质与归属说明</th></tr></thead><tbody>${sources||'<tr><td colspan="5">尚无可用原日贡献</td></tr>'}</tbody></table></div></details><p class="subnote">导出包含本周期全部指标范围、P0、供应商及负责人原日归属累计、日版本和缺日清单。缺项不补0；外部评分不平均为周分或月分。</p>`;
}
async function loadPeriod(){
 const generation=++periodGeneration,slot=$('#period-results'),button=$('#period-export');if(!slot)return;
 const query=periodQuery();periodLoadedQuery=null;button.disabled=true;slot.innerHTML='<p role="status">正在读取已锁定的原日贡献…</p>';
 try{
  const report=await json('/api/periods?'+new URLSearchParams(query));
  if(generation!==periodGeneration||!slot.isConnected)return;
  paintPeriod(report,slot);periodLoadedQuery=query;button.disabled=false;
 }catch(e){if(generation===periodGeneration&&slot.isConnected)slot.innerHTML=`<p class="warning">未能读取：${esc(e.message)}</p>`}
}
document.addEventListener('change',e=>{
 if(!['period-kind','period-start','period-summary-month','period-asof'].includes(e.target.id))return;
 if(e.target.id==='period-kind'){$('#period-start-field').hidden=e.target.value!=='week';$('#period-summary-month-field').hidden=e.target.value!=='mtd'}
 const message=$('#period-message');if(message)message.textContent='';loadPeriod();
});
document.addEventListener('click',async e=>{
 const button=e.target.closest('button');if(!button)return;
 if(button.hasAttribute('data-open-periods')){openPeriods();return}
 if(button.hasAttribute('data-close')||e.target.classList?.contains('modalback')){periodGeneration++;periodLoadedQuery=null;return}
 if(!button.hasAttribute('data-period-refresh')&&!button.hasAttribute('data-period-export'))return;
 button.disabled=true;const message=$('#period-message');
 try{
  if(button.hasAttribute('data-period-refresh')){
   const r=await post('/api/periods/refresh',{});
   if(message?.isConnected){message.textContent=`新登记 ${r.added} 个日贡献；未重新计算原始数据。${r.errors.length?'部分贡献待核查：'+r.errors.map(e=>e.business_date+' '+(names[e.metric]||e.metric)+' '+e.error).join('；'):''}`;await loadPeriod()}
  }else if(periodLoadedQuery){
   const query={...periodLoadedQuery};await blobDownload(await api('/api/periods/export?'+new URLSearchParams(query)),'业务周期汇总及来源.xlsx');
  }
 }catch(err){if(message?.isConnected)message.textContent='操作未完成：'+err.message}
 finally{if(button.isConnected)button.disabled=button.hasAttribute('data-period-export')&&!periodLoadedQuery}
});
