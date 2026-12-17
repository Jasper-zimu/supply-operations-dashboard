"""使用日常工作台已验证的 DM 目录和签名下载协议。"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import requests

ROUTES = (
    (r'hej_master_item/(\d{6})/(\d{2})/(.*)', 'master'),
    (r'env/prod/goods/全(?:量)?门店货源_(\d{4}-\d{2}-\d{2})(.*)', 'store_supply'),
    (r'env/prod/procurementV2Excel/(\d{6})/(\d{2})/plan/(.*)', 'new_plan'),
    (r'houerjia_scheduler_export/scheduler_daily_plan/(\d{6})/(.*)', 'legacy_plan'),
    (r'env/prod/procurementV2Excel/(\d{6})/(\d{2})/order/export/file/(.*)', 'new_orders'),
    (r'env/prod/primateExcel/(\d{6})/(\d{2})/order/export/file/(.*)', 'legacy_orders'),
    (r'her_category_operation/(\d{8})/(.*)', 'categories'),
    (r'env/prod/suggestion-from-lark/(\d{8})/(.*)', 'suggestions'),
)


def route(prefix, tables):
    for pattern, table in ROUTES:
        match = re.fullmatch(pattern, prefix)
        if match:
            *parts, tail = match.groups()
            day = ''.join(parts)
            if len(day) == 6:
                day = day[:4] + '-' + day[4:]
            elif len(day) == 8:
                day = datetime.strptime(day, '%Y%m%d').date().isoformat()
            table_id = str(tables.get(table) or '').strip()
            if not table_id:
                raise ValueError(f'DM 未配置数据表：{table}')
            return table_id, day, tail
    raise ValueError(f'DM 未配置该下载路径：{prefix}')


def configured_bucket(root):
    key = os.environ.get('WORKBENCH_DM_API_KEY', '').strip()
    base = os.environ.get('WORKBENCH_DM_BASE_URL', '').strip()
    tables = {}
    config_path = Path(root) / 'credentials' / 'dm_download.json'
    if config_path.is_file():
        config = json.loads(config_path.read_text(encoding='utf-8-sig'))
        key = key or str(config.get('api_key', '')).strip()
        base = base or str(config.get('base_url', '')).strip()
        tables = config.get('tables', {})
    if not key:
        raise FileNotFoundError('缺少 DM API Key，请配置 credentials/dm_download.json 或 WORKBENCH_DM_API_KEY。')
    if not base:
        raise ValueError('缺少 DM 服务地址，请配置 base_url 或 WORKBENCH_DM_BASE_URL。')
    if not isinstance(tables, dict) or not tables:
        raise ValueError('缺少 DM 数据表配置，请在 credentials/dm_download.json 中填写 tables。')
    return DmBucket(base, key, tables)


class DmBucket:
    def __init__(self, base_url, key, tables):
        self.tables = tables
        self.base = base_url.rstrip('/') + '/api/data/v1/oss/tables/'
        self.headers = {'X-API-Key': key}

    def _post(self, table, action, body):
        for delay in (0, 1, 2, 4, 8):
            if delay:
                time.sleep(delay)
            try:
                response = requests.post(
                    self.base + table + '/' + action, headers=self.headers,
                    json=body, timeout=(10, 45), allow_redirects=False,
                )
            except requests.RequestException:
                continue
            if response.status_code == 200:
                return response.json()
            if response.status_code not in {429, 502, 503, 504}:
                raise RuntimeError(f'DM {action} 请求失败，HTTP {response.status_code}。')
        raise RuntimeError(f'DM {action} 请求重试后仍未成功。')

    def objects(self, prefix):
        table, day, _ = route(prefix, self.tables)
        body = {'date': day, 'values': {}, 'limit': 100}
        for _ in range(1000):
            result = self._post(table, 'files', body)
            for item in result['items']:
                key = item['key']
                if prefix.startswith('hej_master_item/') and key.endswith('/goodsMaster_' + day.replace('-', '') + '.xlsx'):
                    key = f'hej_master_item/{day[:7].replace("-", "")}/{day[-2:]}/牵牛花主档商品-{day.replace("-", "_")}.xlsx'
                if prefix.startswith('her_category_operation/') and key.startswith('env/gray/'):
                    key = key.removeprefix('env/gray/')
                if key.startswith(prefix) and not key.endswith('.done'):
                    yield SimpleNamespace(
                        key=key, remote_key=item['key'], size=int(item['size']),
                        etag=item['etag'],
                        last_modified=int(datetime.fromisoformat(item['last_modified']).timestamp()),
                    )
            cursor = result.get('next_cursor')
            if not cursor:
                return
            if cursor == body.get('cursor'):
                break
            body['cursor'] = cursor
        raise RuntimeError('DM 文件分页未正常结束。')

    def _object(self, key):
        return next((item for item in self.objects(key) if item.key == key), None)

    def head_object(self, key):
        item = self._object(key)
        if item is None:
            raise FileNotFoundError(key)
        return SimpleNamespace(etag=item.etag, content_length=item.size, last_modified=item.last_modified)

    def get_object_to_file(self, key, filename, *, expected_size):
        item = self._object(key)
        if item is None:
            raise FileNotFoundError(key)
        if item.size != expected_size:
            raise ConnectionError('DM 文件大小在下载前已变化')
        table, day, _ = route(key, self.tables)
        body = {'date': day, 'values': {}, 'key': item.remote_key}
        url = self._post(table, 'link', body)['url']
        target = Path(filename)
        identity = None
        try:
            with target.open('wb') as stream:
                for start in range(0, item.size, 16 * 1024**2):
                    end = min(item.size - 1, start + 16 * 1024**2 - 1)
                    for attempt in range(3):
                        try:
                            headers = {'Range': f'bytes={start}-{end}'}
                            if identity is not None:
                                headers['If-Match'] = identity[0]
                            with requests.get(url, stream=True, timeout=(10, 45), allow_redirects=False,
                                              headers=headers) as response:
                                content_range = f'bytes {start}-{end}/{item.size}'
                                if response.status_code == 206 and response.headers.get('Content-Range') != content_range:
                                    raise OSError('对象下载区间与请求不一致')
                                if response.status_code != 206 and not (response.status_code == 200 and end + 1 == item.size and start == 0):
                                    raise OSError('对象下载响应异常')
                                current = response.headers.get('ETag'), response.headers.get('x-oss-hash-crc64ecma')
                                if not all(current) or (identity is not None and current != identity):
                                    raise OSError('DM 签名对象缺少校验值或在下载期间变化')
                                identity = current
                                for chunk in response.iter_content(1024**2):
                                    stream.write(chunk)
                                if stream.tell() != end + 1:
                                    raise OSError('对象下载长度不一致')
                            break
                        except (requests.RequestException, OSError):
                            stream.seek(start)
                            stream.truncate()
                            if attempt == 2:
                                raise RuntimeError(f'DM 对象读取失败：{Path(key).name}') from None
                            url = self._post(table, 'link', body)['url']
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return SimpleNamespace(crc64=identity[1])

