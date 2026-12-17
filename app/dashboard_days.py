"""看板日期映射：精确选择业务日，不借用其他日期填缺。"""
from datetime import date, timedelta

from .refund import REFUND_CUTOVER_PAYMENT

OFFSETS = {'shortage': 1, 'timeliness': 3, 'procurement': 1, 'refund': 30}

def dashboard_days(store, selected, days=14):
    end=date.fromisoformat(selected)
    if not 1 <= days <= 31:
        raise ValueError('查询天数须为1至31天')
    first = end - timedelta(days=days-1)
    versions = store.dashboard_result_versions({
        metric: ((first-timedelta(days=offset)).isoformat(), (end-timedelta(days=offset)).isoformat())
        for metric, offset in OFFSETS.items()
    })
    output=[]
    for i in reversed(range(days)):
        day=end-timedelta(days=i); results={}
        for metric,offset in OFFSETS.items():
            business=(day-timedelta(days=offset)).isoformat()
            results[metric]=None
            use_preferred = metric=='timeliness' or metric=='refund' and business>=REFUND_CUTOVER_PAYMENT
            for version in versions.get((metric,business),()):
                value=store.get_result(metric,business,None if use_preferred else version)
                data=value['data'];pro=data.get('provenance',{})
                observation=pro.get('observation_date') or data.get('observation_date') or pro.get('snapshot_date')
                if observation and observation!=day.isoformat():continue
                results[metric]=value;break
        output.append({'dashboard_date':day.isoformat(),'results':results})
    return output


def export_dashboard(store, selected, days, folder, p0='all', daily_section='core'):
    from pathlib import Path
    from tempfile import NamedTemporaryFile
    import xlsxwriter
    from .export import daily_srm_metrics,owner_columns
    if p0 not in ('all','only','exclude') or daily_section not in ('core','category','owner'):
        raise ValueError('展示筛选无效')
    snapshots=list(reversed(dashboard_days(store,selected,days)))
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(suffix='.xlsx',dir=folder,delete=False) as f:path=Path(f.name)
    with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as wb:
        ws=wb.add_worksheet('日数据趋势');source=wb.add_worksheet('来源与版本')
        owner_view=daily_section=='owner'
        flags=[False] if p0=='exclude' else [True] if p0=='only' else [False,True]
        date_headers=[d['dashboard_date'] for d in snapshots] if not owner_view else [d['dashboard_date']+(' P0' if flag else ' 整体') for d in snapshots for flag in flags]
        ws.write_row(0,0,['板块','负责人' if owner_view else '指标']+date_headers)
        source.write_row(0,0,['看板日期','指标','业务日期','保存版本','结果编号','来源说明','揽收补算版本','时效口径'])
        rows={};source_line=1
        for col,day in enumerate(snapshots,2):
            for metric,result in day['results'].items():
                if not result:continue
                pro=result['data'].get('provenance',{})
                selected_metrics=list(daily_srm_metrics(result['data'].get('metrics',[]),'category'))
                if daily_section=='owner':
                    selected_metrics=[]
                    for owner in owner_columns(result['data'].get('owner_rows',[]),'all',metric):
                        for field,value in owner.items():
                            if field!='负责人' and ('率' in field or '净金额' in field):
                                selected_metrics.append({'key':owner['负责人'],'label':owner['负责人'],'p0':field.startswith('P0'),'rate':value})
                for m in selected_metrics:
                    if metric=='refund' and m.get('p0'):continue
                    if p0=='only' and not m.get('p0') or p0=='exclude' and m.get('p0'):continue
                    section=('起批异常缺品率' if m['key'].startswith('batch') or '起批异常' in str(m.get('dimension')) else 'P0缺品率' if m.get('p0') else '整体缺品率') if metric=='shortage' else {'timeliness':('48H准时发货率' if pro.get('timeliness_basis')=='shipping48h_daily' else '48H有效揽收率'),'procurement':'采购净金额','refund':'商责售后退款率'}[metric]
                    key=(metric,section,m['key']);row=rows.setdefault(key,{'section':section,'label':m['label'],'values':{}})
                    target_col=2+(col-2)*len(flags)+flags.index(bool(m.get('p0'))) if owner_view else col
                    raw=m.get('amount') if m.get('amount') is not None else m.get('rate')
                    row['values'][target_col]=float(raw) if raw is not None else None
                source.write_row(source_line,0,[day['dashboard_date'],metric,result['business_date'],result['revision'],result['id'],pro.get('result_kind',''),pro.get('pickup_candidate_id'),pro.get('timeliness_basis')]);source_line+=1
        for line,row in enumerate(rows.values(),1):
            ws.write_row(line,0,[row['section'],row['label']])
            for col,value in row['values'].items():ws.write(line,col,value)
        ws.freeze_panes(1,2);ws.set_column(0,1,28);ws.set_column(2,days+1,18)
        source.set_column(0,5,25)
    return path
