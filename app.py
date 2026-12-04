import logging

from flask import Flask, request, Response

from src.web_api.fc_http_handler import handler as fc_handler

# 初始化 Flask 应用（本地开发 / 自定义运行时），静态资源由 static/ 提供
app = Flask(__name__, static_folder='static', static_url_path='')

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


def _build_fc_event(req):
    """将 Flask 请求转换为 FC HTTP 事件格式，复用统一 handler。"""
    return {
        "httpMethod": req.method,
        "path": req.path,
        "rawPath": req.path,
        "queryStringParameters": {k: v for k, v in req.args.items()},
        "body": req.get_data(as_text=True),
        "isBase64Encoded": False,
    }


def _to_flask_response(result):
    status_code = result.get("statusCode", 200)
    headers = result.get("headers") or {}
    body = result.get("body", "")
    return Response(
        body,
        status=status_code,
        content_type=headers.get("Content-Type", "application/json; charset=utf-8"),
    )


@app.route('/', methods=['GET'])
def index():
    return app.send_static_file('index.html')


@app.route('/health', methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])
def health():
    return _to_flask_response(fc_handler(_build_fc_event(request), None))


@app.route('/api/<path:path>', methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])
def api_adapter(path):
    return _to_flask_response(fc_handler(_build_fc_event(request), None))


# WSGI 入口（供本地 / 自定义运行时的 WSGI 服务器调用）
def handler(environ, start_response):
    return app(environ, start_response)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=9000, debug=True)
