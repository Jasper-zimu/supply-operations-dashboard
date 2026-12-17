(function () {
  'use strict';
  const LABELS = { shortage: '缺品率', timeliness: '准时发货率', refund: '商责售后退款率', procurement: '采购净金额' };
  const missing = value => value === null || value === undefined || String(value).trim() === '' || !Number.isFinite(Number(value));
  const plain = value => value === null || value === undefined || value === '' ? '暂无数据' : String(value);
  function formatRate(value) { return missing(value) ? '暂无数据' : (Number(value) * 100).toFixed(2) + '%'; }
  function formatMoney(value) { return missing(value) ? '暂无数据' : '¥' + Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function statusLabel(value) { const labels = { pending_recalculation:'待按适用时效口径重算', current: '已达预期日期', behind: '业务日期落后', ahead: '业务日期超前', missing: '结果缺失', waiting: '等待中', preparing: '准备中', queued: '排队中', failed: '失败', skipped: '已跳过', running: '运行中', succeeded: '成功', interrupted: '已中断', cancelled: '已取消', success: '成功', completed: '已完成', pending: '等待中' }; return Object.hasOwn(labels, value) ? labels[value] : '状态未知'; }
  function metricStatusClass(value) { return ['current', 'behind', 'ahead', 'missing'].includes(value) ? value : 'unknown'; }
  function supplierDateSelection(rows, metric, latest, selected) {
    const dates = [...new Set(rows.filter(r => r.metric === metric).map(r => r.date))].sort().reverse();
    return { dates, selected: selected === '' || dates.includes(selected) ? selected : dates.includes(latest) ? latest : dates[0] || '' };
  }
  function csvCell(value) {
    let s = value === null || value === undefined ? '' : String(value);
    // 前导空白同样可能被表格软件忽略；长编号与前导零也必须按文本保留。
    if (/^[\s\uFEFF]*[=+\-@]/.test(s) || /^[\t\r\n]/.test(s) || /^\d{16,}$/.test(s) || /^0\d+/.test(s)) s = "'" + s;
    return '"' + s.replace(/"/g, '""') + '"';
  }
  function toCSV(headers, rows) { return '\uFEFF' + [headers, ...rows].map(row => row.map(csvCell).join(',')).join('\r\n'); }
  function identityMatch(row, f) {
    const query = (f.query || '').trim().toLocaleLowerCase();
    return (!f.owner || row.owner === f.owner) && (!query || [row.supplier, row.supplier_no].some(v => String(v ?? '').toLocaleLowerCase().includes(query)));
  }
  function filterSuppliers(rows, f = {}) {
    return rows.filter(r => (!f.metric || r.metric === f.metric) && (!f.date || r.date === f.date) && identityMatch(r, f) && (!f.p0 || String(r.p0) === f.p0));
  }
  function filterAssessment(rows, f = {}) { return rows.filter(r => identityMatch(r, f)); }
  function paginate(rows, page, size = 50) {
    size = Math.max(1, Math.trunc(size) || 50);
    const pages = Math.max(1, Math.ceil(rows.length / size));
    page = Math.min(pages, Math.max(1, Math.trunc(page) || 1));
    return { rows: rows.slice((page - 1) * size, page * size), total: rows.length, page, pages };
  }
  function trendRows(days, f = {}) {
    const p0 = f.p0 === 'true';
    return days.filter(d => (!f.metric || d.metric === f.metric) && (!f.from || d.date >= f.from) && (!f.to || d.date <= f.to)).map(d => {
      const point = (d.metrics || []).find(m => Boolean(m.p0) === p0 && (f.scope === 'overall' ? !String(m.key).startsWith('partner') : String(m.key).replace(/_p0$/, '') === 'partner'));
      return { date: d.date, metric: d.metric, result_id: d.result_id, revision: d.revision, unit: d.metric === 'procurement' ? 'money' : 'rate', numerator: null, denominator: null, rate: null, amount: null, ...point };
    }).sort((a, b) => a.date.localeCompare(b.date));
  }
  function trendPlotPoints(rows) {
    let previous = null;
    return rows.map(row => {
      // UTC 自然日序号不受本机时区或夏令时影响；不补造缺失日期记录。
      const day = Date.parse(row.date + 'T00:00:00Z') / 86400000;
      const raw = row.metric === 'procurement' ? row.amount : row.rate;
      const value = missing(raw) ? null : Number(raw);
      const connectPrevious = value !== null && Number.isFinite(day) && previous !== null && previous.value !== null && day - previous.day === 1;
      const point = { row, day, value, connectPrevious };
      previous = point;
      return point;
    });
  }
  function downloadURL(snapshot) { return snapshot?.monthly_download_available && snapshot.publication_version ? '/downloads/monthly.xlsx?v=' + encodeURIComponent(snapshot.publication_version) : null; }
  async function refreshData(previous, fetcher) {
    const next = { ...previous };
    const results = await Promise.allSettled(['/api/view', '/api/publication-status'].map(async url => {
      const response = await fetcher(url, { cache: 'no-store', method: 'GET' });
      if (!response.ok) throw new Error('http');
      return response.json();
    }));
    const view = results[0];
    if (view.status === 'fulfilled' && view.value?.schema === 'supply-lan-v1' && view.value.metrics && Array.isArray(view.value.days) && Array.isArray(view.value.suppliers)) {
      next.snapshot = view.value; next.viewError = '';
    } else next.viewError = '看板刷新失败，保留上次成功数据；尚无成功数据时请稍后重试。';
    const publication = results[1];
    if (publication.status === 'fulfilled' && publication.value && typeof publication.value === 'object' && !Array.isArray(publication.value)) {
      next.publication = publication.value; next.statusError = '';
    } else next.statusError = '发布状态刷新失败，当前状态可能已过期。';
    return next;
  }
  const COLORS = { shortage:'#3778ec', timeliness:'#2baa97', refund:'#e7a44b' };
  const OFFSET = {shortage:1,timeliness:3,refund:30,procurement:1};
  function boardDate(row) { if(row.dashboard_date) return row.dashboard_date; const d=new Date(row.date+'T00:00:00Z'); return Number.isFinite(+d)?new Date(+d+(OFFSET[row.metric]||0)*86400000).toISOString().slice(0,10):''; }
  function overallPoint(day) { return (day.metrics||[]).find(m=>!m.p0 && ['total',day.metric].includes(m.key)) || null; }
  function overviewSeries(days, month) { return Object.fromEntries(Object.keys(COLORS).map(metric=>[metric,days.filter(d=>d.metric===metric&&(!month||boardDate(d).startsWith(month))).map(d=>({...overallPoint(d),metric,date:boardDate(d),business_date:d.date,revision:d.revision,result_id:d.result_id})).sort((a,b)=>a.date.localeCompare(b.date))])); }
  function decimal(value) { if(missing(value))return null; const match=String(value).trim().match(/^([+-]?)(\d*)(?:\.(\d*))?$/); if(!match||!(match[2]||match[3])||(match[3]||'').length>9)return null; return BigInt((match[1]==='-'?'-':'')+(match[2]||'0')+(match[3]||'').padEnd(9,'0')); }
  function procurementStructure(rows) {
    const amount=key=>decimal(rows.find(r=>r.key===key&&!r.p0)?.amount), total=amount('total')??amount('procurement'),web=amount('web'),partner=amount('partner'),link=amount('link'),pending=amount('pending'),local=amount('local');
    const complete=[total,web,partner,link,pending,local].every(v=>v!==null), online=link===null||pending===null?null:link+pending;
    const valid=complete&&total>0n&&[partner,online,local].every(v=>v>=0n)&&web===partner+online&&total===web+local;
    return {valid,total:total===null?null:Number(total)/1e9,parts:[partner,online,local].map((v,i)=>({label:['集采商','网采链接','地采'][i],color:['#3778ec','#80afff','#a194d7'][i],amount:v===null?null:Number(v)/1e9,ratio:valid?Number(v)/Number(total):null})),reason:valid?'金额核对一致：网采＝集采商＋网采链接；总额＝网采＋地采。':'采购金额缺类、异常或不闭合，暂停占比展示；网采链接含原待匹配金额。'};
  }
  function mergeChannel(link,pending) { const active=r=>r&&(!missing(r.rate)||(!missing(r.denominator)&&Number(r.denominator)>0)||(!missing(r.numerator)&&Number(r.numerator)>0)); if(active(link)&&active(pending))return {pending:true,rate:null,numerator:null,denominator:null}; return active(pending)?pending:link||pending||null; }
  function metricValue(row,metric) { if(!row)return '待计算'; if(row.pending)return '待汇总'; if(row.unit==='count')return missing(row.rate)?'暂无数据':Number(row.rate).toFixed(2); return metric==='procurement'?formatMoney(row.amount):formatRate(row.rate); }
  function dailyMatrix(days) {
    const dates=[...new Set(days.map(boardDate))].filter(Boolean).sort(), map=new Map();
    const names={total:'全范围整体',web:'网采整体',partner:'集采商',link:'网采链接',local:'地采',local_store:'地采门店',batch:'起批异常整体',batch_partner:'集采商起批异常',batch_link:'网采链接起批异常',local_store_shortage_count:'地采门店缺品数',local_store_supply_count:'地采门店货源数'};
    for(const d of days){ const metrics=d.metrics||[], entries=[];
      for(const m of metrics){if(m.key.includes('pending'))continue; if(m.p0&&d.metric==='refund')continue;
        const base=m.key.replace(/_p0$/,''), lookup=key=>metrics.find(r=>r.key===key);
        let point=m;if(['link','batch_link'].includes(base)&&d.metric!=='procurement')point=mergeChannel(m,lookup(m.key.replace('link','pending')));
        if(base==='link'&&d.metric==='procurement'){const a=decimal(m.amount),b=decimal(lookup(m.p0?'pending_p0':'pending')?.amount);point={...m,amount:a===null||b===null?null:Number(a+b)/1e9};}
        const category=m.dimension?.category2||m.dimension?.category1, label=category||names[base]||(base===d.metric?'全范围整体':null);if(!label)continue;
        entries.push({m,point,label:label+(m.p0?' · P0':''),base});
      }
      for(const category of metrics.filter(m=>m.dimension?.identity==='pending'||m.dimension?.identity==='link')){if(category.p0&&d.metric==='refund')continue;const key=category.key.replace('category:pending:','category:link:'),p0=category.p0?'_p0':'',merged=mergeChannel(metrics.find(m=>m.key==='link'+p0),metrics.find(m=>m.key==='pending'+p0));if(category.dimension.identity==='link'){const existing=entries.find(e=>e.m.key===key);if(existing&&merged?.pending)existing.point={pending:true};continue;}const existing=entries.find(e=>e.m.key===key),point=merged?.pending?{pending:true}:category;if(existing){existing.point=point;continue;}entries.push({m:{...category,key,parent:(category.parent||'pending').replace('pending','link'),dimension:{...category.dimension,identity:'link'}},point,label:(category.dimension.category2||category.dimension.category1)+(category.p0?' · P0':''),base:'link'});}
      for(const pending of metrics.filter(m=>/^(batch_)?pending(_p0)?$/.test(m.key))){const key=pending.key.replace('pending','link');if(!metrics.some(m=>m.key===key))entries.push({m:{...pending,key},point:pending,label:(key.startsWith('batch')?'网采链接起批异常':'网采链接')+(pending.p0?' · P0':''),base:key.replace(/_p0$/,'')});}
      for(const {m,point,label,base}of entries){const id=d.metric+':'+m.key;if(!map.has(id))map.set(id,{id,metric:d.metric,key:m.key,label,category1:m.dimension?.category1,p0:Boolean(m.p0),identity:m.dimension?.identity||base.replace('batch_',''),parent:m.parent?d.metric+':'+m.parent:null,level:m.level||1,cells:{}});map.get(id).cells[boardDate(d)]={...point,business_date:d.date,revision:d.revision};}
    }return {dates,rows:[...map.values()]};
  }
  function supplierMatrix(rows,filter={}) {
    const source=rows.filter(r=>r.p0===false),dates=[...new Set(source.map(boardDate))].filter(Boolean).sort(),groups=new Map();
    source.forEach((r,index)=>{const id=r.supplier_no?'id:'+r.supplier_no:'unidentified:'+index;if(!groups.has(id))groups.set(id,{supplier_no:r.supplier_no,supplier:r.supplier,owners:new Set(),cells:{},records:[]});const g=groups.get(id);g.records.push(r);if(r.owner)g.owners.add(r.owner);const date=boardDate(r);g.cells[date]||={};g.cells[date][r.metric]=r;});
    const query=(filter.query||'').trim().toLocaleLowerCase();return {dates,rows:[...groups.values()].filter(g=>(!filter.owner||g.owners.has(filter.owner))&&(!query||[g.supplier_no,g.supplier].some(v=>String(v||'').toLocaleLowerCase().includes(query)))).map(g=>({...g,owner:g.owners.size>1?'按日期 / 指标查看':[...g.owners][0]||'暂无归属'}))};
  }
  function cardsForDate(snapshot,date){return Object.fromEntries(Object.keys(LABELS).map(metric=>{const day=(snapshot.days||[]).find(d=>d.metric===metric&&boardDate(d)===date);return [metric,{dashboard_date:date,latest_date:day?.date,revision:day?.revision,status:day?.pickup_status==='待重算'?'pending_recalculation':day?'current':'missing',overall:day?overallPoint(day):null,partner:day?.metrics?.find(m=>m.key==='partner')||null,batch:day?.metrics?.find(m=>m.key==='batch')||null}];}));}
  function dateColumns(from,to,board,today){if(!from||!to)return [];const end=[to,board,today].filter(Boolean).sort()[0];if(from>end)return [];const result=[];for(let date=from;date<=end;date=new Date(Date.parse(date+'T00:00:00Z')+86400000).toISOString().slice(0,10))result.push(date);return result;}
  // 沿用正式 dailyRootNodes 的展示语义，保存层级只作为原始来源，不直接决定日报层级。
  function dailyDisplayTree(matrix,metrics=['shortage','timeliness','procurement','refund']) {
    const out=[];
    for(const [metric,group]of [['shortage','shortage'],['shortage','batch'],['timeliness','timeliness'],['procurement','procurement'],['refund','refund']]) {
      if(!metrics.includes(metric))continue;
      for(const identity of (metric==='procurement'?['partner','link','local']:['partner','link']))for(const p0 of metric==='refund'?[false]:[false,true]) {
        const key=(group==='batch'?'batch_':'')+identity+(p0?'_p0':''),source=matrix.rows.find(r=>r.metric===metric&&r.key===key),id=group+':'+key;
        const root={id,key,metric,group,identity,p0,label:({partner:'集采商',link:'网采链接',local:'地采'}[identity])+' · '+(p0?'P0':'整体'),level:1,parent:null,cells:source?.cells||{}};out.push(root);
        if(metric!=='shortage')continue;
        const categories=new Map();
        for(const row of matrix.rows) {
          if(row.metric!==metric||row.identity!==identity||row.p0!==p0||!row.key.startsWith('category:'))continue;
          if((row.category1==='起批异常')!==(group==='batch'))continue;
          const category=row.category1||'其他分类';if(!categories.has(category))categories.set(category,[]);categories.get(category).push(row);
        }
        for(const [category,leaves]of categories) {
          const parent=id+':category:'+category;out.push({id:parent,key:parent,metric,group,identity,p0,label:category,level:2,parent:id,structural:true,cells:{}});
          for(const leaf of leaves)out.push({...leaf,id:id+':leaf:'+leaf.key,group,level:3,parent});
        }
      }
    }
    return {dates:matrix.dates,rows:out};
  }

  function ownerMatrix(days){const dates=[...new Set(days.map(boardDate))].sort(),owners=new Map();for(const day of days)for(const row of day.owner_rows||[]){if(row.identity!=='partner'||!row.owner||/^(未匹配|待匹配|未知|待核查)$/.test(row.owner)||day.metric==='refund'&&row.p0)continue;if(!owners.has(row.owner))owners.set(row.owner,{owner:row.owner,cells:{}});const cells=owners.get(row.owner).cells,date=boardDate(day);cells[date]||={};cells[date][day.metric]||={};cells[date][day.metric][row.p0?'p0':'overall']={...row,business_date:day.date,revision:day.revision};}return{dates,rows:[...owners.values()]};}

  function dailyExportModel(model){return{headers:['指标','明细',...model.dates],rows:model.rows.map(r=>[r.group==='batch'?'起批异常':LABELS[r.metric],r.label,...model.dates.map(d=>r.structural?'分类明细':metricValue(r.cells[d],r.metric))])};}
  function ownerExportModel(model,p0=''){const headers=['负责人','看板日','指标',...(p0==='true'?['P0']:p0==='false'?['整体']:['整体','P0'])],rows=[];for(const row of model.rows)for(const date of model.dates)for(const [metric,point]of Object.entries(row.cells[date]||{})){if(metric==='refund'&&p0==='true')continue;rows.push([row.owner,date,LABELS[metric],...(p0==='true'?[metricValue(point.p0,metric)]:p0==='false'?[metricValue(point.overall,metric)]:[metricValue(point.overall,metric),metric==='refund'?'不展示':metricValue(point.p0,metric)])]);}return{headers,rows};}
  const ONLINE_COLORS={partner_shortage:'#3778ec',link_shortage:'#8b78d3',timeliness:'#2baa97',refund:'#e7a44b'};
  const ONLINE_LABELS={partner_shortage:'集采商缺品率',link_shortage:'网采链接缺品率',timeliness:LABELS.timeliness,refund:LABELS.refund};
  function onlineOverviewCards(snapshot,date){
    const base=cardsForDate(snapshot,date),shortage=(snapshot.days||[]).find(d=>d.metric==='shortage'&&boardDate(d)===date),procurement=(snapshot.days||[]).find(d=>d.metric==='procurement'&&boardDate(d)===date),lookup=(day,key)=>day?.metrics?.find(m=>m.key===key)||null;
    return [
      {...base.shortage,key:'partner_shortage',label:ONLINE_LABELS.partner_shortage,scope:'集采商',overall:lookup(shortage,'partner'),partner:null},
      {...base.shortage,key:'link_shortage',label:ONLINE_LABELS.link_shortage,scope:'网采链接',overall:mergeChannel(lookup(shortage,'link'),lookup(shortage,'pending')),partner:null},
      {...base.shortage,key:'batch',label:'起批异常',scope:'网采整体',overall:base.shortage.batch,partner:lookup(shortage,'batch_partner')},
      {...base.timeliness,key:'timeliness',label:date<'2026-11-20'?'准时揽收率':LABELS.timeliness,scope:'网采整体'},
      {...base.refund,key:'refund',label:LABELS.refund,scope:'网采整体'},
      {...base.procurement,key:'procurement',label:'采购净金额',scope:'集采商＋网采链接＋地采'}
    ];
  }
  function onlineOverviewSeries(days,month){
    return Object.fromEntries(Object.keys(ONLINE_COLORS).map(key=>[key,days.filter(d=>d.metric===(key.endsWith('_shortage')?'shortage':key)&&(!month||boardDate(d).startsWith(month))).map(day=>{
      const card=onlineOverviewCards({days:[day]},boardDate(day)).find(c=>c.key===key);
      return {...card.overall,metric:key,date:boardDate(day),business_date:day.date,revision:day.revision,result_id:day.result_id};
    }).sort((a,b)=>a.date.localeCompare(b.date))]));
  }
  function onlineProcurementStructure(rows){
    return procurementStructure(rows);
  }
  const api = { onlineOverviewCards,onlineOverviewSeries,onlineProcurementStructure,formatRate,formatMoney,statusLabel,metricStatusClass,toCSV,filterSuppliers,filterAssessment,paginate,trendRows,trendPlotPoints,downloadURL,refreshData,supplierDateSelection,overviewSeries,procurementStructure,mergeChannel,dailyMatrix,supplierMatrix,boardDate,metricValue,cardsForDate,dateColumns,dailyDisplayTree,ownerMatrix,dailyExportModel,ownerExportModel };
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  if(typeof document==='undefined')return;
  const $=id=>document.getElementById(id),val=id=>$(id).value;
  function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(cls)n.className=cls;return n;}
  function svgEl(tag,attrs={},text){const n=document.createElementNS('http://www.w3.org/2000/svg',tag);for(const[k,v]of Object.entries(attrs))n.setAttribute(k,String(v));if(text!==undefined)n.textContent=text;return n;}
  function setText(id,value){$(id).textContent=value;}
  let state={},assessmentPage=1,refreshing=false,focused=null,monthInitialized=false;
  const collapsed=new Set(),rangeModes={daily:'recent'};let dailySection='core',abnormalRange='';
  function options(id,pairs){const n=$(id),selected=n.value;n.replaceChildren(...pairs.map(([value,label])=>{const o=el('option',label);o.value=value;return o;}));n.value=pairs.some(p=>p[0]===selected)?selected:pairs[0]?.[0]||'';}
  function showPage(page){document.querySelectorAll('[data-view]').forEach(n=>n.hidden=n.dataset.view!==page);document.querySelectorAll('nav [data-page]').forEach(n=>{n.classList.toggle('active',n.dataset.page===page);n.setAttribute('aria-current',n.dataset.page===page?'page':'false');});setText('page-title',{overview:'运营总览',daily:'日数据趋势',assessment:'供应商积分与罚款',data:'数据与运行'}[page]||'运营总览');}
  function tip(node,row,metric){const content=(ONLINE_LABELS[metric]||LABELS[metric])+'：'+metricValue(row,metric)+'\n看板日：'+(row.dashboard_date||row.date)+'\n业务日：'+plain(row.business_date||row.date)+'\n版本：'+plain(row.revision)+(row.owner?'\n负责人：'+row.owner:'');node.setAttribute('title',content);return content;}
  function renderCards(snapshot){const cards=[];for(const m of onlineOverviewCards(snapshot,val('board-date'))){const key=m.key,card=el('article',undefined,'card');card.append(el('h3',m.label),el('div',metricValue(m.overall,key),'value'),el('p',m.scope+' · 业务日 '+plain(m.latest_date)));if(m.partner)card.append(el('p','集采商：'+metricValue(m.partner,key)));card.append(el('span',m.status==='current'?'已保存结果':'待计算','status '+metricStatusClass(m.status)));const details=el('details');details.append(el('summary','结果版本与明细'),el('p','看板日：'+plain(m.dashboard_date)+' · 版本：'+plain(m.revision)),el('p','分子 / 分母：'+plain(m.overall?.numerator)+' / '+plain(m.overall?.denominator)),el('p',key==='procurement'?'采购合计＝集采商＋网采链接＋地采；按保存净金额展示。':'按保存事实展示，不含地采'));card.append(details);cards.push(card);}$('metric-cards').replaceChildren(...cards);setText('notice',snapshot.notice||'各指标按成熟业务日展示；月考核金额仅供参考。');setText('publication-meta',(snapshot.supplier_directory?'供应商范围：SRM合作中且有合作店铺 · 商管同步：'+plain(snapshot.supplier_directory.queried_at)+' · ':'')+'快照生成：'+plain(snapshot.generated_at)+' · 发布版本：'+plain(snapshot.publication_version));const url=downloadURL(snapshot),link=$('monthly-download');link.hidden=!url;if(url)link.href=url;else link.removeAttribute('href');}

  function focusSeries(metric){focused=focused===metric?null:metric;applyFocus();}
  function applyFocus(){document.querySelectorAll('[data-series]').forEach(n=>{const active=!focused||n.dataset.series===focused;n.style.opacity=active?'1':'.16';if(n.tagName.toLowerCase()==='button')n.setAttribute('aria-pressed',String(n.dataset.series===focused));});setText('focus-info',focused?'已突出'+(ONLINE_LABELS[focused]||LABELS[focused])+'；再次点击、空白处、Esc 或恢复按钮可还原。':'集采商、网采链接缺品率分别展示，其余指标均为网采范围；统一 0—100% 纵轴，点击折线或图例可突出指标。');}
  function renderChart(){const month=val('overview-month'),series=onlineOverviewSeries(state.snapshot?.days||[],month),host=$('trend-chart');const svg=svgEl('svg',{viewBox:'0 0 900 330',role:'img','aria-label':'月度网采指标趋势，固定0至100%纵轴，横轴为看板日'});const count=new Date(Number(month.slice(0,4)),Number(month.slice(5,7)),0).getDate()||31,x=day=>55+(Number(day.slice(-2))-1)/Math.max(1,count-1)*820,y=v=>270-v*240;
    for(let pct=0;pct<=100;pct+=20){svg.append(svgEl('line',{x1:55,y1:y(pct/100),x2:875,y2:y(pct/100),stroke:'#e5ecf5'}),svgEl('text',{x:43,y:y(pct/100)+4,'text-anchor':'end'},pct+'%'));}
    for(let d=1;d<=count;d++){if(count>20&&d%2===0&&d!==count)continue;svg.append(svgEl('text',{x:x(month+'-'+String(d).padStart(2,'0')),y:299,'text-anchor':'middle'},String(d)));}
    const legend=$('trend-legend');legend.replaceChildren();for(const[metric,color]of Object.entries(ONLINE_COLORS)){const b=el('button',(ONLINE_LABELS[metric]||LABELS[metric]));b.type='button';b.dataset.series=metric;const dot=el('span',undefined,'dot');dot.style.background=color;b.prepend(dot);b.addEventListener('click',()=>focusSeries(metric));legend.append(b);const g=svgEl('g',{'data-series':metric,class:'series'});let previous=null;for(const p of trendPlotPoints(series[metric])){if(p.value===null||p.value<0||p.value>1){previous=null;continue;}const row={...p.row,dashboard_date:p.row.date},cx=x(p.row.date),cy=y(p.value);if(previous&&p.connectPrevious){const line=svgEl('line',{x1:previous.x,y1:previous.y,x2:cx,y2:cy,stroke:color,'stroke-width':2.4});line.addEventListener('click',e=>{e.stopPropagation();focusSeries(metric);});g.append(line);}const dot=svgEl('circle',{cx,cy,r:4,fill:color,tabindex:0,role:'button','aria-label':(ONLINE_LABELS[metric]||LABELS[metric])+' '+formatRate(p.value)});const content=tip(dot,row,metric);dot.append(svgEl('title',{},content));dot.addEventListener('click',e=>{e.stopPropagation();focusSeries(metric);});dot.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();focusSeries(metric);}});dot.addEventListener('pointermove',e=>{setText('chart-tip',content);$('chart-tip').hidden=false;$('chart-tip').style.left=Math.min(e.clientX+14,window.innerWidth-260)+'px';$('chart-tip').style.top=Math.max(8,e.clientY-115)+'px';});dot.addEventListener('pointerleave',()=>{$('chart-tip').hidden=true;});g.append(dot);previous={x:cx,y:cy};}svg.append(g);}svg.addEventListener('click',()=>{focused=null;applyFocus();});host.replaceChildren(svg);applyFocus();}
  function renderProcurement(){const day=(state.snapshot?.days||[]).find(d=>d.metric==='procurement'&&boardDate(d)===val('board-date')),result=onlineProcurementStructure(day?.metrics||[]),host=$('procurement-structure');host.replaceChildren(el('div',formatMoney(result.total),'big'),el('p',day?'看板日 '+boardDate(day)+' · 业务日 '+day.date+' · 版本 '+plain(day.revision):'所选看板日采购待计算','muted'));const bar=el('div',undefined,'stack');if(result.valid)for(const part of result.parts){const segment=el('span');segment.style.width=part.ratio*100+'%';segment.style.background=part.color;segment.title=part.label+' '+formatMoney(part.amount);bar.append(segment);}host.append(bar);for(const part of result.parts){const line=el('div',undefined,'structure-row'),name=el('span',part.label),dot=el('i',undefined,'dot');dot.style.background=part.color;name.prepend(dot);line.append(name,el('span',formatMoney(part.amount)),el('span',result.valid?(part.ratio*100).toFixed(2)+'%':'—'));host.append(line);}host.append(el('p',result.reason,result.valid?'muted':'warning'),el('p','网采链接金额＝原网采链接＋原待匹配；仅合并金额，不叠加缺品计数或比率。','muted'));}
  function basicTable(host,headers,rows,classes={}){const t=el('table'),head=el('thead'),tr=el('tr'),body=el('tbody');headers.forEach((h,i)=>tr.append(el('th',h,classes[i])));head.append(tr);rows.forEach(row=>{const tr=el('tr');row.forEach((value,i)=>{const td=el('td',undefined,classes[i]);if(value instanceof Node)td.append(value);else td.textContent=plain(value);tr.append(td);});body.append(tr);});t.append(head,body);$(host).replaceChildren(rows.length?t:el('p','当前筛选暂无数据','empty'));return t;}
  function rangedDays(){return(state.snapshot?.days||[]).filter(d=>boardDate(d)<=val('board-date')&&(!val('daily-from')||boardDate(d)>=val('daily-from'))&&(!val('daily-to')||boardDate(d)<=val('daily-to')));}
  function dailyModel(){const model=dailyDisplayTree(dailyMatrix(rangedDays()));model.dates=dateColumns(val('daily-from')||model.dates[0],val('daily-to')||model.dates.at(-1),val('board-date'),new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'}));const scope=val('daily-scope'),p0=val('daily-p0'),level=Number(val('daily-level'));return {...model,rows:model.rows.filter(r=>(!scope||r.identity===scope)&&(!p0||String(r.p0)===p0)&&(!level||r.level<=level))};}
  function renderOwners(){const model=ownerMatrix(rangedDays());model.dates=dateColumns(val('daily-from')||model.dates[0],val('daily-to')||model.dates.at(-1),val('board-date'),new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'}));const t=el('table',undefined,'daily-matrix'),head=el('thead'),hr=el('tr'),body=el('tbody');['负责人','指标明细',...model.dates].forEach((h,i)=>hr.append(el('th',h,i===0?'metricgroup':i===1?'detailname':'')));head.append(hr);for(const row of model.rows){const tr=el('tr');tr.append(el('td',row.owner,'metricgroup'),el('td','集采商 · 四项指标','detailname'));for(const date of model.dates){const td=el('td');for(const metric of ['shortage','timeliness','procurement','refund']){if(metric==='refund'&&val('daily-p0')==='true')continue;const point=row.cells[date]?.[metric],line=el('div',undefined,'ownervalue');line.append(el('small',LABELS[metric]));const values=el('span');if(val('daily-p0')!=='true')values.append(el('span',metricValue(point?.overall,metric)));if(metric!=='refund'&&val('daily-p0')!=='false')values.append(el('small','P0 '+metricValue(point?.p0,metric),'ownerp0'));line.append(values);td.append(line);}tr.append(td);}body.append(tr);}t.append(head,body);$('daily-table').replaceChildren(model.rows.length?t:el('p','所选范围暂无保存的集采负责人数据','empty'));setText('daily-count','负责人按已保存的集采商历史归属展示，不虚构网采链接归属；'+model.dates.length+' 个看板日。');}

  function renderDaily(){
    const range=[val('board-date'),val('daily-from'),val('daily-to'),val('daily-p0')].join('|');
    if(abnormalRange!==range){abnormalRange=range;$('daily-abnormal-details')?.invalidate?.();}
    if(dailySection==='owners'){renderOwners();return;}
    const model=dailyModel(),t=el('table',undefined,'daily-matrix'),thead=el('thead'),hr=el('tr'),body=el('tbody');
    ['指标名称','指标明细',...model.dates].forEach((h,i)=>hr.append(el('th',h,i===0?'metricgroup':i===1?'detailname':'')));thead.append(hr);
    const map=new Map(model.rows.map(r=>[r.id,r])),visible=[];
    for(const r of model.rows){let parent=r.parent,hidden=false,visited=new Set();while(parent&&!visited.has(parent)){visited.add(parent);if(collapsed.has(parent)){hidden=true;break;}parent=map.get(parent)?.parent;}if(!hidden)visible.push(r);}
    const titles={shortage:'缺品率',batch:'起批异常',timeliness:'准时发货率',procurement:'采购净金额',refund:'商责售后退款率'};
    for(const group of ['shortage','batch','timeliness','procurement','refund']){
      const rows=visible.filter(r=>r.group===group);
      rows.forEach((r,index)=>{
        const tr=el('tr');tr.dataset.level=r.level;tr.dataset.group=group;if(index===0){tr.className='metricstart';const name=el('td',undefined,'metricgroup'),label=el('div',titles[group],'metricgroup-label');name.rowSpan=rows.length;name.append(label);tr.append(name);}
        const detail=el('td',undefined,'detailname'),inner=el('div',undefined,'detailinner');inner.style.paddingLeft=(r.level-1)*18+'px';const hasChildren=model.rows.some(c=>c.parent===r.id);
        if(hasChildren){const button=el('button',collapsed.has(r.id)?'▸':'▾','tree');button.setAttribute('aria-label',(collapsed.has(r.id)?'展开':'收起')+r.label);button.setAttribute('aria-expanded',String(!collapsed.has(r.id)));button.addEventListener('click',()=>{collapsed.has(r.id)?collapsed.delete(r.id):collapsed.add(r.id);renderDaily();});inner.append(button);}else inner.append(el('span',undefined,'treespacer'));
        inner.append(el('span',r.label,r.p0?'p0':''));detail.append(inner);tr.append(detail);
        if(r.structural){const td=el('td','分类明细','classificationhint');td.colSpan=model.dates.length||1;tr.append(td);}else for(const date of model.dates){const point=r.cells[date],td=el('td',metricValue(point,r.metric));if(point)tip(td,{...point,dashboard_date:date},r.metric);tr.append(td);}
        body.append(tr);
      });
    }
    t.append(thead,body);$('daily-table').replaceChildren(model.dates.length?t:el('p','当前范围暂无可展示日期','empty'));setText('daily-count',model.dates.length+' 个看板日 · '+visible.length+' 项指标明细。渠道整体/P0 → 分类组 → 分类明细；悬停查看业务日与版本。');
  }
  function pagination(prefix,page){setText(prefix+'-page','共 '+page.total+' 家 · 第 '+page.page+' / '+page.pages+' 页');$(prefix+'-prev').disabled=page.page<=1;$(prefix+'-next').disabled=page.page>=page.pages;}
  const assessmentHeaders=['集采商编号','集采商名称','负责人','采购净金额','缺品率','缺品参考罚款','48H发货率','发货参考罚款','商责退款率','退款参考罚款','第1期反馈分','第2期反馈分','第3期反馈分','第4期反馈分','反馈参考罚款','参考总金额','缺品基数','迟发基数','退款基数','反馈扣分','反馈奖励分','人工罚款','红线罚款'];
  function assessmentRows(){return filterAssessment(state.snapshot?.assessment?.rows||[],{owner:val('assessment-owner'),query:val('assessment-query')});}
  function assessmentCells(rows){return rows.map(r=>[r.supplier_no,r.supplier,r.owner,formatMoney(r.procurement),formatRate(r.shortage_rate),formatMoney(r.fines?.shortage),formatRate(r.timely_rate),formatMoney(r.fines?.timeliness),formatRate(r.refund_rate),formatMoney(r.fines?.refund),...[0,1,2,3].map(i=>r.feedback_scores?.[i]),formatMoney(r.fines?.feedback),formatMoney(r.fines?.total),r.shortage_base,r.late_base,r.refund_base,r.feedback_deduction,r.feedback_reward,formatMoney(r.manual_fine),formatMoney(r.redline_fine)]);}
  let scoreSignature='';
  function renderAssessment(){const model=state.snapshot?.supplier_assessment,host=$('supplier-score-assessment');if(model&&host&&window.SupplierScoreUI){const signature=JSON.stringify([model,val('board-date')]);if(signature!==scoreSignature){window.SupplierScoreUI.mount(host,model,{asof:val('board-date'),publication:()=>state.snapshot?.publication_version});scoreSignature=signature;}if($('legacy-monthly-assessment'))$('legacy-monthly-assessment').hidden=true;return;}if($('legacy-monthly-assessment'))$('legacy-monthly-assessment').hidden=false;const a=state.snapshot?.assessment,rows=assessmentRows(),page=paginate(rows,assessmentPage);assessmentPage=page.page;setText('assessment-meta',a?plain(a.month)+' · '+plain(a.purpose)+' · '+plain(a.supplier_count)+' 家 · 参考总金额 '+formatMoney(a.total_fines)+' · 发货口径：'+(a.timeliness_basis==='shipping48h'?'48H 发货':'口径未知')+' · 范围日期 '+plain(a.cohort_date)+' · 订单观察日期 '+plain(a.order_observation):'暂无月度参考数据');const classes={0:'fixedname',4:'fine',6:'fine',8:'fine',13:'fine',14:'fine total-fine'},displayRows=assessmentCells(page.rows).map(row=>{const identity=el('div',plain(row[1]));identity.append(el('small',plain(row[0])));return [identity,...row.slice(2)];});basicTable('assessment-table',['供应商 / 编号',...assessmentHeaders.slice(2)],displayRows,classes);pagination('assessment',page);}
  function renderStatus(){const p=state.publication||{},host=$('refresh-status');host.replaceChildren(...[state.viewError,state.statusError,p.error?'服务端发布刷新失败：'+p.error:''].filter(Boolean).map(m=>el('p',m,'error')));const a=p.automation||state.snapshot?.automation,node=$('automation');node.replaceChildren(el('p','最近检查：'+plain(p.last_check)+' · 最近成功发布：'+plain(p.last_success)+' · 发布版本：'+plain(p.generation)));for(const[k,m]of Object.entries(state.snapshot?.metrics||{}))node.append(el('p',(LABELS[k]||k)+' · 最新业务日 '+plain(m.latest_date)+' · 预期 '+plain(m.expected_date)+' · '+statusLabel(m.status)));if(a){node.append(el('p','自动计算：'+(a.enabled===true?'已启用':a.enabled===false?'未启用':'状态未知')+' · 开始时间 '+plain(a.start_time)+' · 重试间隔 '+plain(a.retry_minutes)+' 分钟'));for(const run of(a.runs||[]).slice(0,12))node.append(el('p',plain(run.dashboard_date)+' · '+(LABELS[run.metric]||'未知指标')+' · '+statusLabel(run.status)));}}
  function renderSnapshot(){const snapshot=state.snapshot;if(!snapshot)return;const owners=rows=>[['','全部负责人'],...[...new Set(rows.map(r=>r.owner).filter(Boolean))].sort().map(o=>[o,o])];options('assessment-owner',owners(snapshot.assessment?.rows||[]));if(!monthInitialized){const latest=(snapshot.days||[]).map(boardDate).filter(Boolean).sort().at(-1);const today=new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'});$('board-date').max=today;$('board-date').value=latest&&latest<today?latest:today;$('overview-month').value=val('board-date').slice(0,7);monthInitialized=true;setRange('daily','recent');}renderCards(snapshot);renderChart();renderProcurement();renderDaily();renderAssessment();}
  async function refresh(){if(refreshing)return;refreshing=true;$('refresh').disabled=true;setText('refresh','正在刷新…');const previous=state.snapshot,controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),20000);try{state=await refreshData(state,(url,options)=>fetch(url,{...options,signal:controller.signal}));if(state.snapshot!==previous)renderSnapshot();renderStatus();}finally{clearTimeout(timeout);refreshing=false;$('refresh').disabled=false;setText('refresh','刷新数据');}}
  function exportCSV(name,headers,rows){const blob=new Blob([toCSV(headers,rows)],{type:'text/csv;charset=utf-8;'}),url=URL.createObjectURL(blob),a=el('a');a.href=url;a.download=name+'.csv';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}
  function renderRangeControls(prefix){const month=val(prefix+'-month');if(!/^\d{4}-\d{2}$/.test(month))return;const end=new Date(Number(month.slice(0,4)),Number(month.slice(5,7)),0).getDate(),host=$(prefix+'-weeks');host.replaceChildren();let index=0;for(let day=1;day<=end;day++){const date=month+'-'+String(day).padStart(2,'0');if(new Date(date+'T00:00:00Z').getUTCDay()!==1)continue;index++;const last=new Date(Date.parse(date+'T00:00:00Z')+6*86400000).toISOString().slice(0,10),button=el('button','第'+index+'周','week-chip');button.type='button';button.dataset.weekTarget=prefix;button.append(el('small',date.slice(5).replace('-','/')+'—'+last.slice(5).replace('-','/')));button.classList.toggle('active',rangeModes[prefix]==='calendar-week'&&val(prefix+'-from')===date);button.addEventListener('click',()=>{setRange(prefix,'calendar-week',date);renderDaily();});host.append(button);}document.querySelectorAll('[data-target="'+prefix+'"][data-range]').forEach(b=>b.classList.toggle('active',b.dataset.range===rangeModes[prefix]));const next=document.querySelector('[data-target="'+prefix+'"][data-week-shift="1"]'),start=val(prefix+'-from');if(next)next.disabled=!start||new Date(Date.parse(start+'T00:00:00Z')+7*86400000).toISOString().slice(0,10)>val('board-date');}
  function setRange(prefix,kind,anchor){rangeModes[prefix]=kind;const board=val('board-date')||new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'});if(!val(prefix+'-month'))$(prefix+'-month').value=board.slice(0,7);let end=board,start=board;if(kind==='month'){const month=val(prefix+'-month');start=month+'-01';end=new Date(Date.UTC(Number(month.slice(0,4)),Number(month.slice(5,7)),0)).toISOString().slice(0,10);}else if(kind==='recent')start=new Date(Date.parse(end+'T00:00:00Z')-6*86400000).toISOString().slice(0,10);else if(kind==='calendar-week'){const reference=anchor||board,d=new Date(reference+'T00:00:00Z');start=new Date(+d-((d.getUTCDay()+6)%7)*86400000).toISOString().slice(0,10);end=new Date(Date.parse(start+'T00:00:00Z')+6*86400000).toISOString().slice(0,10);}$(prefix+'-from').value=start;$(prefix+'-to').value=end;renderRangeControls(prefix);}
  $('board-date').addEventListener('change',()=>{if(!val('board-date'))return;if(rangeModes.daily!=='custom'){$('daily-month').value=val('board-date').slice(0,7);setRange('daily',rangeModes.daily);}renderCards(state.snapshot||{});renderProcurement();renderDaily();});
  $('daily-month').addEventListener('change',()=>{if(!/^\d{4}-\d{2}$/.test(val('daily-month')))return;setRange('daily','month');renderDaily();});
  document.querySelectorAll('[data-week-shift]').forEach(b=>b.addEventListener('click',()=>{const prefix=b.dataset.target,date=new Date(Date.parse(val(prefix+'-from')+'T00:00:00Z')+Number(b.dataset.weekShift)*7*86400000).toISOString().slice(0,10);setRange(prefix,'calendar-week',date);renderDaily();}));
  document.querySelectorAll('[data-jump-latest]').forEach(b=>b.addEventListener('click',()=>{const host=$('daily-table');host.scrollLeft=host.scrollWidth;}));
  document.querySelectorAll('[data-latest-date]').forEach(b=>b.addEventListener('click',()=>{const latest=(state.snapshot?.days||[]).map(boardDate).sort().at(-1);if(latest){$('board-date').value=latest;$('board-date').dispatchEvent(new Event('change'));}}));
  document.querySelectorAll('[data-range]').forEach(b=>b.addEventListener('click',()=>{setRange(b.dataset.target,b.dataset.range);renderDaily();}));
  document.querySelectorAll('nav [data-page]').forEach(button=>button.addEventListener('click',()=>showPage(button.dataset.page)));
  $('overview-month').addEventListener('change',()=>{if(!/^\d{4}-\d{2}$/.test(val('overview-month')))return;renderChart();});
  $('trend-reset').addEventListener('click',()=>{focused=null;applyFocus();});document.addEventListener('keydown',e=>{if(e.key==='Escape'){focused=null;applyFocus();$('chart-tip').hidden=true;}});
  for(const id of['daily-from','daily-to','daily-scope','daily-p0','daily-level'])$(id).addEventListener('change',()=>{if(id==='daily-from'||id==='daily-to')rangeModes.daily='custom';renderRangeControls('daily');renderDaily();});
  document.querySelectorAll('[data-daily-section]').forEach(b=>b.addEventListener('click',()=>{dailySection=b.dataset.dailySection;document.querySelectorAll('[data-daily-section]').forEach(n=>n.classList.toggle('active',n===b));$('daily-level').value=dailySection==='classification'?'3':'1';$('daily-scope').disabled=dailySection==='owners';$('daily-level').disabled=dailySection==='owners';collapsed.clear();renderDaily();}));
  for(const id of['assessment-owner','assessment-query'])$(id).addEventListener(id.endsWith('query')?'input':'change',()=>{assessmentPage=1;renderAssessment();});
  for(const[direction,delta]of[['prev',-1],['next',1]])$('assessment-'+direction).addEventListener('click',()=>{assessmentPage+=delta;renderAssessment();});
  $('daily-export').addEventListener('click',()=>{const model=dailySection==='owners'?ownerExportModel(ownerMatrix(rangedDays()),val('daily-p0')):dailyExportModel(dailyModel());exportCSV(dailySection==='owners'?'负责人日报_当前筛选':'日数据_当前筛选',model.headers,model.rows);});
  const abnormalButton=$('daily-abnormal'),abnormalHost=$('daily-abnormal-details');
  abnormalButton?.addEventListener('click',()=>{
    if(!window.AbnormalDetailsUI)return;
    abnormalHost.hidden=!abnormalHost.hidden;
    abnormalButton.setAttribute('aria-expanded',String(!abnormalHost.hidden));
    if(abnormalHost.hidden)return;
    const note=el('p','按当前日数据日期查询集采商异常。','muted'),panel=el('div');abnormalHost.replaceChildren(note,panel);
    const filter=window.AbnormalDetailsUI.mount(panel,{scope:'daily',range:()=>{
      const dates=dailyModel().dates;
      return {start:dates[0]||'',end:dates.at(-1)||'',p0:val('daily-p0')==='true',publication:state.snapshot?.publication_version};
    }});
    filter.focus();
    abnormalHost.invalidate=filter.invalidate;
  });
  $('assessment-export').addEventListener('click',()=>exportCSV('月罚款参考_非应缴_当前筛选',assessmentHeaders,assessmentCells(assessmentRows())));
  $('refresh').addEventListener('click',refresh);showPage('overview');refresh();setInterval(refresh,60000);
}());
