const test=require('node:test'),assert=require('node:assert/strict'),lan=require('../lan.js');
test('总览三线使用看板日且仅选全范围整体，不误选起批或渠道',()=>{
 const days=[{date:'2026-11-01',dashboard_date:'2026-11-04',metric:'timeliness',revision:3,metrics:[{key:'batch',rate:.8},{key:'total',rate:.9}]}];
 const rows=lan.overviewSeries(days,'2026-11'); assert.equal(rows.timeliness[0].date,'2026-11-04');assert.equal(rows.timeliness[0].business_date,'2026-11-01'); assert.equal(rows.timeliness[0].rate,.9);
});
test('采购三类按精确金额核对，pending只并金额，缺类或不闭合暂停占比',()=>{
 const rows=[{key:'total',amount:'0.600'},{key:'web',amount:'.300'},{key:'partner',amount:'.100'},{key:'link',amount:'.100'},{key:'pending',amount:'.100'},{key:'local',amount:'.300'}];
 const result=lan.procurementStructure(rows);assert.equal(result.valid,true);assert.deepEqual(result.parts.map(p=>p.amount),[.1,.2,.3]);assert.equal(lan.procurementStructure(rows.slice(0,-1)).valid,false);
 assert.equal(lan.procurementStructure(rows.map(r=>r.key==='total'?{...r,amount:'.601'}:r)).valid,false);
});
test('旧link和pending缺品双方有效时不相加，空渠道可沿用另一原记录',()=>{
 assert.equal(lan.mergeChannel({rate:.1,denominator:10},{rate:.2,denominator:10}).pending,true);
 assert.equal(lan.mergeChannel({rate:null,denominator:0},{rate:.2,denominator:10}).rate,.2);
});
test('日报横向列按看板日排序并保留业务日，分类不伪造',()=>{
 const rows=lan.dailyMatrix([{metric:'shortage',date:'2026-11-02',dashboard_date:'2026-11-03',revision:4,metrics:[{key:'partner',rate:.2},{key:'category:partner:链接异常:库存不足',parent:'partner',level:4,dimension:{identity:'partner',category1:'链接异常',category2:'库存不足'},rate:null}]}]);
 assert.deepEqual(rows.dates,['2026-11-03']);assert.equal(rows.rows[0].cells['2026-11-03'].business_date,'2026-11-02');assert.equal(rows.rows[1].label,'库存不足');assert.equal(rows.rows[1].parent,'shortage:partner');
});
test('供应商跨日期按主体编号合并；无编号不按名称强行合并，历史负责人可检索',()=>{
 const rows=[{supplier_no:'001',supplier:'甲',owner:'张',metric:'shortage',dashboard_date:'2026-11-03',date:'2026-11-02',rate:.1,p0:false},{supplier_no:'001',supplier:'甲',owner:'李',metric:'timeliness',dashboard_date:'2026-11-03',date:'2026-10-31',rate:.9,p0:false},{supplier:'同名',metric:'shortage',dashboard_date:'2026-11-03',p0:false},{supplier:'同名',metric:'timeliness',dashboard_date:'2026-11-03',p0:false}];
 const all=lan.supplierMatrix(rows);assert.equal(all.rows.length,3);assert.equal(lan.supplierMatrix(rows,{owner:'李'}).rows.length,1);assert.equal(all.rows[0].owner,'按日期 / 指标查看');assert.equal(all.rows[0].cells['2026-11-03'].timeliness.rate,.9);
});
test('采购P0空金额不借用全部等级，店均数量保留数量单位',()=>{
 const d={date:'2026-11-01',metric:'procurement',metrics:[{key:'partner',p0:false,amount:'10'},{key:'link',p0:false,amount:'2'},{key:'pending',p0:false,amount:'3'},{key:'link_p0',p0:true,amount:null},{key:'pending_p0',p0:true,amount:null}]};
 assert.equal(lan.dailyMatrix([d]).rows.find(r=>r.key==='link_p0').cells['2026-11-02'].amount,null);
 assert.equal(lan.metricValue({unit:'count',rate:3.5},'shortage'),'3.50');
});
test('已保存pending分类映射网采链接，双方汇总有数据时分类待汇总而不假并集',()=>{
 const metrics=[{key:'link',rate:null,denominator:0},{key:'pending',rate:.2,denominator:10},{key:'category:pending:价格异常:价格过高',parent:'pending',dimension:{identity:'pending',category1:'价格异常',category2:'价格过高'},rate:.2,denominator:10}];
 let model=lan.dailyMatrix([{date:'2026-11-01',metric:'shortage',metrics}]);let category=model.rows.find(r=>r.key==='category:link:价格异常:价格过高');assert.ok(category);assert.equal(category.identity,'link');assert.equal(category.cells['2026-11-02'].rate,.2);
 metrics[0]={key:'link',rate:.1,denominator:10};model=lan.dailyMatrix([{date:'2026-11-01',metric:'shortage',metrics}]);category=model.rows.find(r=>r.key==='category:link:价格异常:价格过高');assert.equal(category.cells['2026-11-02'].pending,true);
});
test('选定看板日卡片不借用其他日最新值，指标各自保留成熟业务日',()=>{
 const s={days:[{metric:'shortage',dashboard_date:'2026-11-12',date:'2026-11-11',metrics:[{key:'total',rate:.2}]}],metrics:{procurement:{latest_date:'2026-11-08',overall:{amount:'10'}}}};
 const cards=lan.cardsForDate(s,'2026-11-12');assert.equal(cards.shortage.overall.rate,.2);assert.equal(cards.shortage.latest_date,'2026-11-11');assert.equal(cards.procurement.overall,null);assert.equal(cards.procurement.dashboard_date,'2026-11-12');
});
test('查询日期列跨月连续并截断至所选看板日和今天',()=>{
 assert.deepEqual(lan.dateColumns('2026-10-30','2026-11-03','2026-11-01','2026-11-12'),['2026-10-30','2026-10-31','2026-11-01']);assert.deepEqual(lan.dateColumns('2026-11-03','2026-11-01','2026-11-12','2026-11-12'),[]);
});
test('正式日报展示树以渠道整体为一级、分类组二级、叶三级，起批独立成组',()=>{
 const metrics=[{key:'total',level:1,rate:.1},{key:'partner',level:3,parent:'web',rate:.2},{key:'partner_p0',p0:true,level:3,parent:'web_p0',rate:.3},{key:'batch_partner',level:2,rate:.4},{key:'category:partner:链接异常:库存不足',parent:'partner',level:4,dimension:{identity:'partner',category1:'链接异常',category2:'库存不足'},rate:.01},{key:'category:partner:起批异常:强凑过高',parent:'partner',level:4,dimension:{identity:'partner',category1:'起批异常',category2:'强凑过高'},rate:.04}];
 const tree=lan.dailyDisplayTree(lan.dailyMatrix([{metric:'shortage',date:'2026-11-11',metrics}]),['shortage']);
 const root=tree.rows.find(r=>r.key==='partner'&&r.group==='shortage');assert.equal(root.level,1);assert.equal(root.parent,null);assert.equal(tree.rows.some(r=>r.key==='total'),false);
 const group=tree.rows.find(r=>r.structural&&r.label==='链接异常');assert.equal(group.level,2);assert.equal(group.parent,root.id);const leaf=tree.rows.find(r=>r.label==='库存不足');assert.equal(leaf.level,3);assert.equal(leaf.parent,group.id);
 const batch=tree.rows.find(r=>r.label==='强凑过高');assert.equal(batch.group,'batch');assert.equal(tree.rows.find(r=>r.id===batch.parent).parent,'batch:batch_partner');assert.equal(batch.cells['2026-11-12'].rate,.04);
 assert.equal(tree.rows.filter(r=>r.level===1&&r.identity==='partner').length,4);
});
test('负责人日报仅归集已保存集采负责人，按日期保留四指标与P0并排',()=>{
 const m=lan.ownerMatrix([{metric:'shortage',date:'2026-11-11',owner_rows:[{identity:'partner',owner:'张三',p0:false,rate:.2},{identity:'partner',owner:'张三',p0:true,rate:.3},{identity:'link',owner:'虚构归属',rate:.9}]},{metric:'refund',date:'2026-10-13',owner_rows:[{identity:'partner',owner:'张三',p0:false,rate:.01},{identity:'partner',owner:'张三',p0:true,rate:.8}]}]);
 assert.deepEqual(m.rows.map(r=>r.owner),['张三']);assert.equal(m.rows[0].cells['2026-11-12'].shortage.p0.rate,.3);assert.equal(m.rows[0].cells['2026-11-12'].refund.p0,undefined);
});
test('日报导出沿用界面指标组，起批分类独立、结构行标为分类明细',()=>{
 const out=lan.dailyExportModel({dates:['2026-11-12'],rows:[{metric:'shortage',group:'batch',label:'强凑过高',cells:{'2026-11-12':{rate:.04}}},{metric:'shortage',group:'batch',structural:true,label:'起批异常',cells:{}}]});assert.deepEqual(out.rows,[['起批异常','强凑过高','4.00%'],['起批异常','起批异常','分类明细']]);
});
test('负责人导出遵循P0筛选，商责不输出P0',()=>{
 const model={dates:['2026-11-12'],rows:[{owner:'张三',cells:{'2026-11-12':{shortage:{overall:{rate:.2},p0:{rate:.3}},refund:{overall:{rate:.01}}}}}]};
 const only=lan.ownerExportModel(model,'true');assert.deepEqual(only.headers,['负责人','看板日','指标','P0']);assert.deepEqual(only.rows,[['张三','2026-11-12','缺品率','30.00%']]);
 const all=lan.ownerExportModel(model,'false');assert.deepEqual(all.headers,['负责人','看板日','指标','整体']);assert.deepEqual(all.rows,[['张三','2026-11-12','缺品率','20.00%'],['张三','2026-11-12','商责售后退款率','1.00%']]);
 const both=lan.ownerExportModel(model,'');assert.equal(both.rows[1].at(-1),'不展示');
});
