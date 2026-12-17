(function (global) {
  'use strict';
  const metrics = {shortage:'缺品 SKU', batch:'起批异常 SKU', late:'未准时订单', refund:'商责退款', procurement:'采购来源异常'};
  const el = (tag, content) => {
    const node = document.createElement(tag);
    if (content != null) node.textContent = content;
    return node;
  };
  function button(label, action) {
    const node = el('button', label);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }
  function table(headers, rows) {
    const wrapper = el('div');
    wrapper.className = 'score-tablewrap';
    const grid = el('table'), head = el('thead'), title = el('tr'), body = el('tbody');
    for (const header of headers) {
      const cell = el('th', header);
      cell.scope = 'col';
      title.append(cell);
    }
    for (const values of rows) {
      const line = el('tr');
      for (const value of values) line.append(el('td', value));
      body.append(line);
    }
    head.append(title);
    grid.append(head, body);
    wrapper.append(grid);
    return wrapper;
  }

  function mount(container, options) {
    const controls = el('div'), supplierLabel = el('label', '供应商'), supplier = el('input');
    controls.className = 'score-controls';
    supplier.type = 'search';
    supplier.maxLength = 128;
    supplier.placeholder = '完整名称或业务编号';
    supplier.value = options.supplier || '';
    supplierLabel.append(supplier);
    const metricLabel = el('label', '异常指标'), metric = el('select');
    for (const [key, label] of Object.entries(metrics)) {
      if (options.scope !== 'daily' && ['batch', 'procurement'].includes(key)) continue;
      const item = el('option', label);
      item.value = key;
      metric.append(item);
    }
    metricLabel.append(metric);
    const status = el('p'), results = el('div'), sources = el('details'), navigation = el('div');
    status.setAttribute('role', 'status');
    navigation.className = 'score-pagination';
    const sourceTitle = el('summary', '查看每日来源状态');
    sources.append(sourceTitle);
    sources.hidden = true;
    const request = options.request || (url => fetch(url, {cache:'no-store'}));
    const root = el('section');
    root.className = 'supplier-score score-box';
    let sequence = 0, active;

    function invalidate() {
      sequence++;
      active = undefined;
      status.textContent = '';
      results.replaceChildren();
      navigation.replaceChildren();
      sources.hidden = true;
    }
    function makeQuery() {
      const range = options.range(metric.value);
      const query = new URLSearchParams({supplier:supplier.value.trim(), metric:metric.value, scope:options.scope, start:range.start, end:range.end});
      if (range.p0 && metric.value !== 'refund') query.set('p0', 'true');
      if (range.publication) query.set('publication', range.publication);
      if (options.month) query.set('month', options.month);
      if (options.monthlyVersion) query.set('monthly_version', options.monthlyVersion);
      if (range.versions) query.set('versions', JSON.stringify(range.versions));
      return query;
    }
    async function response(params) {
      const out = await request('/api/abnormal-details?' + params);
      if (!out.ok) {
        let payload;
        try { payload = await out.json(); } catch {}
        throw new Error(typeof payload?.detail === 'string' ? payload.detail : '异常明细查询失败，请核对供应商及日期');
      }
      return out;
    }
    async function load(page = 1, fresh = false) {
      const seq = ++sequence;
      const query = fresh ? makeQuery() : new URLSearchParams(active.query);
      if (!query.get('supplier') || !query.get('start') || !query.get('end') || query.get('start') > query.get('end')) {
        status.textContent = '请输入完整供应商名称或业务编号，并选择有效日期范围。';
        return;
      }
      if (!fresh) query.set('stamp', active.stamp);
      query.set('page', String(page));
      search.disabled = true;
      download.disabled = true;
      status.textContent = '正在核对已保存异常明细…';
      try {
        const data = await (await response(query)).json();
        if (seq !== sequence) return;
        active = {query:query.toString(), stamp:data.stamp, supplier:data.supplier_no};
        const pending = data.sources.filter(item => item.status !== 'ready').length;
        const allPending = pending === data.sources.length;
        const outcome = allPending ? '所查日期均待来源或核查' : pending ? `已核对 ${data.total} 条异常，${pending} 个日期待处理` : `${data.total} 条异常 · 来源齐备`;
        status.textContent = `${data.supplier_no} · ${outcome}` + (metric.value === 'procurement' ? ' · 采购异常用于核查，不能与净额相加' : '');
        results.replaceChildren(data.rows.length ? table(data.headers, data.rows) : el('p', allPending ? '' : pending ? '已有来源中暂无异常记录。' : '所查日期无异常。'));
        sources.hidden = false;
        const sourceRows = data.sources.map(item => [item.day, item.business_date, item.status === 'ready' ? '来源齐备' : item.issue || '待处理：无对应保存结果或补算版本', item.count, item.source]);
        sources.replaceChildren(sourceTitle, table(['查询日期','业务日期','来源状态','异常条数','结果版本'], sourceRows));
        const last = Math.max(1, Math.ceil(data.total / data.page_size));
        const prev = button('上一页', () => load(page-1)), next = button('下一页', () => load(page+1));
        prev.disabled = page <= 1;
        next.disabled = page >= last;
        navigation.replaceChildren(prev, el('span', `第 ${page} / ${last} 页`), next);
      } catch (error) {
        if (seq !== sequence) return;
        active = undefined;
        status.textContent = error.message;
        results.replaceChildren();
        navigation.replaceChildren();
        sources.hidden = true;
      } finally {
        if (seq === sequence) {
          search.disabled = false;
          download.disabled = !active;
        }
      }
    }
    const search = button('查看异常明细', () => {invalidate(); load(1, true);});
    const download = button('下载异常 CSV', async () => {
      if (!active) return;
      const query = new URLSearchParams(active.query);
      const name = `${metrics[query.get('metric')]}_${active.supplier}_${query.get('start')}_${query.get('end')}.csv`;
      query.set('stamp', active.stamp);
      query.set('format', 'csv');
      download.disabled = true;
      try {
        const blob = await (await response(query)).blob();
        const url = URL.createObjectURL(blob), link = el('a');
        link.href = url;
        link.download = name;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) { status.textContent = error.message; }
      finally { download.disabled = !active; }
    });
    download.disabled = true;
    supplier.addEventListener('input', () => {invalidate(); search.disabled = false; download.disabled = true;});
    metric.addEventListener('change', () => {invalidate(); search.disabled = false; download.disabled = true;});
    supplier.addEventListener('keydown', event => {if (event.key === 'Enter') {event.preventDefault(); search.click();}});
    controls.append(supplierLabel, metricLabel, search, download);
    root.append(controls, status, results, sources, navigation);
    container.replaceChildren(root);
    return {invalidate() {invalidate(); search.disabled = false; download.disabled = true;}, focus() {supplier.focus();}};
  }
  global.AbnormalDetailsUI = {mount};
})(window);
