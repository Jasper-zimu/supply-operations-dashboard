/* 正式本地前端：所有业务值来自本机已保存结果，展示筛选不重算汇总。 */
'use strict';
function visibleMetrics(rows,mode,depth,overrides){
 const byKey=new Map(rows.map(r=>[r.key,r]));
 return rows.filter(r=>{
  if(r.p0&&/商责/.test(r.label||''))return false;
  if(mode==='only'&&!r.p0||mode==='exclude'&&r.p0)return false;
  let parent=r.parent;const visited=new Set();
  while(parent){if(visited.has(parent))return false;visited.add(parent);const p=byKey.get(parent);if(!p)break;if(overrides.has(parent)?!overrides.get(parent):Number(p.level||1)>=depth)return false;parent=p.parent;}
  return true;
 });
}
function overallMetric(rows){return rows.find(r=>!r.p0&&['total','overall','overall_shortage','timeliness','procurement','refund'].includes(r.key))||rows.find(r=>!r.p0&&/^(整体|全国)缺品率$/.test(r.label||''))||null;}
function srmSupplierRows(rows,owner='',supplier=''){return (Array.isArray(rows)?rows:[]).filter(r=>r.identity==='partner'&&!r.p0&&(!owner||(r.owner||'未匹配')===owner)&&(!supplier||r.supplier===supplier));}
function srmDailyMetrics(rows,section){
 const all=Array.isArray(rows)?rows:[],byKey=new Map(all.map(r=>[r.key,r]));
 return all.flatMap(r=>{let node=r,level=1;const seen=new Set();while(node&&!['partner','partner_p0'].includes(node.key)){if(seen.has(node.key))return [];seen.add(node.key);node=byKey.get(node.parent);level++;}if(!node)return [];if(section==='核心指标'&&r.key.startsWith('category:'))return [];return [{...r,level,parent:level===1?null:r.parent,dimension:level===1?'集采商':r.dimension}];});
}
function knownOwner(owner){return !!owner&&!/^(未匹配|待匹配|未知|待核查)$/.test(owner);}
function srmOwnerRows(rows){
 const grouped=new Map();for(const r of rows||[]){if(r.identity!=='partner'||!knownOwner(r.owner))continue;if(!grouped.has(r.owner))grouped.set(r.owner,{owner:r.owner});grouped.get(r.owner)[r.p0?'p0':'overall']=r;}return [...grouped.values()];
}
function supplierMatches(row,query){const q=String(query||'').trim().toLocaleLowerCase();return !q||[row.supplier,row.supplier_no,row.supplier_code,row.supplier_id,row.business_code].some(v=>String(v||'').toLocaleLowerCase().includes(q));}
function selectSavedVersion(rows,date,requested){return {version:requested&&rows.some(r=>r.business_date===date&&String(r.id)===requested)?requested:'',invalid:!!requested&&!rows.some(r=>r.business_date===date&&String(r.id)===requested)};}
function percent(n){return n===null||n===undefined||!Number.isFinite(Number(n))?'—':(Number(n)*100).toFixed(2)+'%';}
function validDate(s){return /^\d{4}-\d{2}-\d{2}$/.test(s)&&!isNaN(Date.parse(s))&&new Date(s+'T00:00:00Z').toISOString().slice(0,10)===s;}
function validDates(a,b){return validDate(a)&&validDate(b)&&Date.parse(b)-Date.parse(a)===86400000;}
function calculationDates(metric,date){const offset={shortage:1,procurement:1,timeliness:3,refund:30}[metric]??1;const business_date=new Date(Date.parse(date+'T00:00:00Z')-offset*86400000).toISOString().slice(0,10);return {business_date,...(metric==='shortage'?{supply_date:business_date}:{}),snapshot_date:date,observation_date:date};}
function displayDimension(value){
 const names={partner:'集采商',web:'网采',local:'地采',link:'链接商',pending:'待核实身份',overall:'整体',total:'整体',batch:'起批异常'};
 const values=typeof value==='object'&&value?Object.values(value):[value];
 return values.filter(Boolean).map(v=>names[v]||(/[\u4e00-\u9fff]/.test(String(v))?String(v):'')).filter(Boolean).join(' / ')||'集采商';
}
function dailyBlocks(days,view='核心指标',mode='all'){
 const blocks=[];
 for(const metric of ['shortage','timeliness','procurement','refund']){
  const kinds=metric==='shortage'&&view!=='负责人'?['overall','p0','batch']:['combined'];
  for(const kind of kinds){
   if(kind==='overall'&&mode==='only'||kind==='p0'&&mode==='exclude')continue;
   const lists=days.map(day=>{
    const result=day.results?.[metric],body=result?.data||{};
    if(view==='负责人')return srmOwnerRows(body.owner_rows).filter(row=>mode==='only'?!!row.p0:mode==='exclude'?!!row.overall:true).map(row=>({...row,key:row.owner,label:row.owner,level:1,parent:null}));
    const rows=Array.isArray(body.metrics)?body.metrics:[],byKey=new Map(rows.map(r=>[r.key,r]));
    const roots=kind==='batch'?['batch_partner','batch_partner_p0']:kind==='overall'?['partner']:kind==='p0'?['partner_p0']:['partner','partner_p0'];
    return rows.flatMap(r=>{
     if(mode==='only'&&!r.p0||mode==='exclude'&&r.p0||r.p0&&metric==='refund')return [];
     let node=r,level=1;const seen=new Set();while(node&&!roots.includes(node.key)){if(seen.has(node.key))return [];seen.add(node.key);node=byKey.get(node.parent);level++;}
     if(!node)return [];
     return [{...r,level,parent:level===1?null:r.parent,dimension:displayDimension(r.dimension)}];
    });
   });
   const unique=new Map();for(const list of lists)for(const row of list)if(!unique.has(row.key))unique.set(row.key,row);
   const rows=[...unique.values()].map(row=>({...row,cells:days.map((day,i)=>({row:view==='负责人'?(lists[i].find(r=>r.key===row.key)?.overall||null):(lists[i].find(r=>r.key===row.key)||null),p0:view==='负责人'?(lists[i].find(r=>r.key===row.key)?.p0||null):null,business_date:day.results?.[metric]?.business_date||null,revision:day.results?.[metric]?.revision||null}))}));
   blocks.push({id:metric+':'+kind,metric,kind,rows});
  }
 }
 return blocks;
}
if(typeof module!=='undefined')module.exports={visibleMetrics,overallMetric,percent,validDates,srmSupplierRows,srmDailyMetrics,srmOwnerRows,supplierMatches,selectSavedVersion,dailyBlocks,displayDimension,calculationDates};
