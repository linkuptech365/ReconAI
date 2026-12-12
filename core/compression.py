"""
JSON 响应 Gzip 压缩（不依赖第三方包）。

只压缩 200 状态、未编码过、体积超过阈值的 application/json 响应；
文件下载等 direct_passthrough 流式响应原样放行。
"""
import gzip

from flask import request

MIN_COMPRESS_BYTES = 1024
COMPRESS_LEVEL = 5


def _client_accepts_gzip():
    for part in request.headers.get('Accept-Encoding', '').split(','):
        name, _, params = part.strip().partition(';')
        if name.strip().lower() not in ('gzip', 'x-gzip'):
            continue
        quality = params.replace(' ', '').lower()
        return quality not in ('q=0', 'q=0.0', 'q=0.00', 'q=0.000')
    return False


def setup_gzip(app):
    @app.after_request
    def gzip_json_response(response):
        if (
            response.status_code != 200
            or response.direct_passthrough
            or response.mimetype != 'application/json'
            or 'Content-Encoding' in response.headers
            or not _client_accepts_gzip()
        ):
            return response

        body = response.get_data()
        if len(body) < MIN_COMPRESS_BYTES:
            return response

        response.set_data(gzip.compress(body, compresslevel=COMPRESS_LEVEL))
        response.headers['Content-Encoding'] = 'gzip'
        response.vary.add('Accept-Encoding')
        return response
