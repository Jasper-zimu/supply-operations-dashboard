const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let JSDOM;
try {
  ({JSDOM} = require(process.env.LAN_DOM_MODULE || path.resolve(__dirname, '../../核对资料/界面恢复_20261112/dom-test-runtime/node_modules/jsdom')));
} catch {}
const flush = () => new Promise(resolve => setImmediate(resolve));
const source = name => fs.readFileSync(path.resolve(__dirname, '..', name), 'utf8');

test('按选中考核月与供应商查询异常，分页和CSV跟随同一版本', {skip: !JSDOM}, async () => {
  const dom = new JSDOM('<div id="mount"></div>', {url: 'http://localhost/', runScripts:'outside-only'});
  const {window: w} = dom, d = w.document, requests = [];
  try {
    w.eval(source('abnormal-details.js'));
    w.eval(source('score-ui.js'));
    w.URL.createObjectURL = () => 'blob:test';
    w.URL.revokeObjectURL = () => {};
    w.HTMLAnchorElement.prototype.click = () => {};
    const result = {supplier_no:'XNS-000006', total:51, rows:[['<img src=x>']], headers:['SKU'], page_size:50,
                    stamp:'fixed', sources:[{status:'ready'},{status:'pending'}]};
    const request = async url => {
      requests.push(new URL(url, w.location.href).searchParams);
      return {ok:true, json:async()=>result, blob:async()=>new w.Blob(['csv'])};
    };
    const supplier = {supplier:'安徽商颜化妆品有限公司', supplier_no:'XNS-000006', current_score:100};
    w.SupplierScoreUI.mount(d.querySelector('#mount'), {start_date:'2026-11-20', asof:'2026-12-01', status:'current', suppliers:[supplier],
                            monthly_reports:[{month:'2026-11', status:'complete', result_version:'monthly-v1', period:{start:'2026-11-19',end:'2026-11-30'}, rows:[supplier]}]}, {request});
    d.querySelector('[data-mode="month"]').click();
    const month = d.querySelector('[aria-label="考核月份"]');
    month.value = '2026-11';
    month.dispatchEvent(new w.Event('change'));
    d.querySelector('[data-score-supplier]').click();
    const button = label => Array.from(d.querySelectorAll('button')).find(node => node.textContent === label && node.closest('[data-score-detail]'));
    button('查看异常明细').click();
    await flush();
    const query = requests[0];
    assert.equal(query.get('supplier'), 'XNS-000006');
    assert.equal(query.get('scope'), 'monthly');
    assert.equal(query.get('start'), '2026-11-19');
    assert.equal(query.get('end'), '2026-11-30');
    assert.equal(query.get('monthly_version'), 'monthly-v1');
    assert.match(d.querySelector('[data-score-detail]').textContent, /1 个日期待处理/);
    assert.equal(d.querySelectorAll('img').length, 0);
    button('下一页').click();
    await flush();
    assert.equal(requests[1].get('page'), '2');
    assert.equal(requests[1].get('stamp'), 'fixed');
    button('下载异常 CSV').click();
    await flush();
    assert.equal(requests[2].get('format'), 'csv');
    assert.equal(requests[2].get('stamp'), 'fixed');
  } finally { dom.window.close(); }
});
