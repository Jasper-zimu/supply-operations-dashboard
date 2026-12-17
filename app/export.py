"""从已保存结果导出，严格共用供应商、负责人和P0筛选；超过Excel行数分表。"""
from pathlib import Path
import json
import tempfile
import xlsxwriter

MAX_ROWS=1048576


def query_matches(row, query):
    needle=(query or '').strip().casefold()
    return not needle or any(needle in str(row.get(k) or '').casefold() for k in ('supplier','supplier_code','supplier_no','supplier_id','business_code'))


def daily_srm_metrics(rows, section):
    indexed={r['key']:r for r in rows}
    for row in rows:
        current=row; seen=set(); level=1
        while current and current['key'] not in ('partner','partner_p0','batch_partner','batch_partner_p0'):
            if current['key'] in seen: current=None; break
            seen.add(current['key']);current=indexed.get(current.get('parent'));level+=1
        if current is None or (section=='core' and row['key'].startswith('category:')): continue
        yield {**row,'level':level,'parent':None if level==1 else row.get('parent'),'dimension':'集采商' if level==1 else row.get('dimension')}


def owner_columns(rows, p0, metric='shortage', *, historical_timeliness=False):
    grouped={}
    for row in rows:
        owner=row.get('owner')
        if row.get('identity')!='partner' or not owner or owner in ('待匹配','未匹配','待核查','未知'):continue
        grouped.setdefault(owner,{})[bool(row.get('p0'))]=row
    for owner, pair in grouped.items():
        output={'负责人':owner}
        for flag,prefix in ((False,''),(True,'P0')):
            if (p0=='only' and not flag) or (p0=='exclude' and flag):continue
            row=pair.get(flag,{})
            if metric=='procurement':output[prefix+'采购净金额']=row.get('amount')
            else:
                labels={'shortage':('缺品率','缺品SKU数','供给SKU数'),'timeliness':('准时发货率（历史发货口径）' if historical_timeliness else '48H有效揽收率','准时订单SKU数','考核订单SKU数'),'refund':('商责售后退款率','商责退款金额','有效采购金额')}[metric]
                output.update({prefix+label:row.get(key) for label,key in zip(labels,('rate','numerator','denominator'))})
        yield output


def display_detail_value(key,value,pickup=False):
    if pickup and key=='备注状态':
        return {'准时发货':'准时揽收','超时发货':'超时揽收','延迟未发':'未有效揽收'}.get(value,value)
    return value


def matches(row,supplier=None,owner=None,p0='all'):
    if supplier and str(row.get('supplier',row.get('供应商',''))) != supplier: return False
    if owner and str(row.get('owner',row.get('负责人',''))) != owner: return False
    flag=row.get('p0',row.get('is_p0',row.get('P0',False)))
    flag=flag is True or str(flag).lower() in ('true','1','是','p0')
    return p0=='all' or (p0=='only' and flag) or (p0=='exclude' and not flag)


def create_export(result, output_dir, supplier=None,owner=None,p0='all',scope='all',daily_section='core',supplier_query=''):
    if p0 not in ('all','only','exclude'): raise ValueError('P0筛选必须为all、only或exclude')
    if scope not in ('all','srm_suppliers','srm_daily'): raise ValueError('导出范围不正确')
    if daily_section not in ('core','category','owner'):raise ValueError('日趋势页签不正确')
    srm_only=scope in ('srm_suppliers','srm_daily')
    if scope=='srm_suppliers': p0='exclude'  # 供应商分析固定整体指标，P0不单列。
    output_dir=Path(output_dir); output_dir.mkdir(parents=True,exist_ok=True)
    from .supplier_directory import load_directory
    directory=load_directory(output_dir.parent) if scope=='srm_suppliers' else None
    handle=tempfile.NamedTemporaryFile(suffix='.xlsx',dir=output_dir,delete=False); path=Path(handle.name); handle.close()
    wb=xlsxwriter.Workbook(str(path),{'constant_memory':True,'strings_to_formulas':False,'strings_to_urls':False})
    header=wb.add_format({'bold':True,'bg_color':'#E4EDF6'})
    def write_rows(name,rows,columns=None):
        ws=None; number=0; line=0
        for row in rows:
            if columns is None: columns=list(row)
            if ws is None or line>=MAX_ROWS:
                number+=1; ws=wb.add_worksheet(name if number==1 else f'{name}_{number}')
                ws.write_row(0,0,columns,header); ws.freeze_panes(1,0); ws.set_column(0,len(columns)-1,22); line=1
            values=[row.get(k) for k in columns]
            values=[json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v for v in values]
            ws.write_row(line,0,values); line+=1
        if ws is None:
            ws=wb.add_worksheet(name); ws.write(0,0,'当前筛选无记录')
    data=result['data']
    from .pickup_history import confirmed_pickup
    pickup=result.get('metric')=='timeliness' and confirmed_pickup(data)
    try:
        # 全局汇总在供应商/负责人筛选时不冒充筛选后的指标。
        if scope=='srm_daily' and daily_section=='owner':
            write_rows('负责人指标',owner_columns(data.get('owner_rows',[]),p0,result.get('metric','shortage'),historical_timeliness=result.get('metric')=='timeliness' and not pickup))
        elif scope=='srm_daily' and not supplier and not owner:
            write_rows('指标汇总',(r for r in daily_srm_metrics(data.get('metrics',[]),daily_section) if matches(r,p0=p0)))
        elif not supplier and not owner and not srm_only:
            write_rows('指标汇总',(r for r in data.get('metrics',[]) if matches(r,p0=p0)))
        if scope!='srm_daily' or daily_section!='owner':
            supplier_rows=data.get('supplier_rows',[])
            if directory is not None:supplier_rows=directory.project(supplier_rows,partner_only=True)
            write_rows('供应商汇总',(r for r in supplier_rows if matches(r,supplier,owner,p0) and (not srm_only or r.get('identity')=='partner') and query_matches(r,supplier_query)))
        import pyarrow.parquet as pq
        names={'batch_shortage':'起批异常明细','web_shortage':'网采缺品明细','local_shortage':'地采缺品明细','web_supply':'网采供给明细','local_supply':'地采供给明细'}
        for key,filename in data.get('details',{}).items():
            file=Path(filename)
            if not file.is_file(): raise ValueError(f'历史核查明细不存在：{file}')
            parquet=pq.ParquetFile(file)
            schema=parquet.schema_arrow.names
            if srm_only and 'identity' not in schema: raise ValueError(f'{key}缺少保存的SRM身份字段，无法可靠筛选集采商')
            for requested, candidates, label in ((supplier,('supplier','供应商'),'供应商'),(owner,('owner','负责人'),'负责人'),(p0=='only',('p0','is_p0','P0'),'P0')):
                if requested and not any(x in schema for x in candidates): raise ValueError(f'{key}缺少{label}字段，无法可靠筛选')
            def rows(source=parquet):
                for batch in source.iter_batches(batch_size=20000):
                    for row in batch.to_pylist():
                        if directory is not None:
                            projected=directory.project([row])
                            if not projected:continue
                            row=projected[0]
                        if matches(row,supplier,owner,'only' if p0=='only' else 'all') and (not srm_only or row.get('identity')=='partner') and query_matches(row,supplier_query): yield {k:display_detail_value(k,v,pickup) for k,v in row.items()}
            write_rows(names.get(key,key)[:25],rows(),schema+(['saved_owner'] if directory is not None and 'saved_owner' not in schema else []))
        metadata=[{'项目':'业务日期','内容':result['business_date']},{'项目':'结果版本','内容':result['id']},
            {'项目':'归属版本','内容':result['mapping_version']},{'项目':'规则版本','内容':result['rule_version']},
            {'项目':'P0版本','内容':result.get('p0_version') or '待清单'}, {'项目':'筛选','内容':{'supplier':supplier,'owner':owner,'p0':p0,'supplier_query':supplier_query}},
            {'项目':'页面范围','内容':('日数据趋势：仅保存的SRM集采商身份，页签'+daily_section) if scope=='srm_daily' else '供应商分析：仅保存的SRM集采商身份，整体指标，不单列P0' if srm_only else '当前结果核查范围'},
            {'项目':'P0展示口径','内容':{'all':'整体包含P0，同时展示P0子行；核查明细保留全部商品','only':'仅展示P0子行；核查明细仅保留P0商品','exclude':'仅隐藏P0子行，整体仍包含P0；核查明细保留全部商品'}[p0]},
            {'项目':'输入与来源','内容':result.get('inputs')},{'项目':'原归属快照','内容':result.get('mapping')},
            {'项目':'完整结果元数据','内容':{k:v for k,v in data.items() if k not in ('metrics','supplier_rows')}}]
        if result.get('metric')=='timeliness':
            metadata.append({'项目':'时效指标口径','内容':'48H有效揽收' if pickup else '历史发货口径；仅供旧版本复核'})
            if pickup:
                metadata.append({'项目':'原保存规则版本','内容':result['rule_version']})
                next(entry for entry in metadata if entry['项目']=='规则版本')['内容']=data['provenance']['pickup_rule_version']
        # Excel单元格最多32767字符；来源和映射分段保留，禁止静默截断。
        chunks=[]
        for entry in metadata:
            value=entry['内容']
            if isinstance(value,(dict,list)): value=json.dumps(value,ensure_ascii=False)
            if isinstance(value,str) and len(value)>30000:
                chunks.extend({'项目':entry['项目']+f'（分段{i//30000+1}）','内容':value[i:i+30000]} for i in range(0,len(value),30000))
            else: chunks.append(entry)
        write_rows('来源版本',chunks)
    except Exception:
        wb.close(); path.unlink(missing_ok=True); raise
    wb.close(); return path
