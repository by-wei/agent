"""在表单解析和临时文件落盘前限制上传请求体大小。"""

from fastapi import HTTPException
from starlette.responses import JSONResponse


class UploadSizeLimitMiddleware:
    # 保存下游应用和允许的最大请求体字节数。
    def __init__(self, app, max_body_bytes: int):
        self.app = app
        self.max_body_bytes = max_body_bytes

    # 先校验声明长度，再包装接收器按实际流入字节数限制上传。
    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].rstrip("/") not in {"/documents/upload", "/documents/upload/async"}
        ):
            await self.app(scope, receive, send)
            return
        detail = "上传请求超过大小限制"
        for name, value in scope.get("headers", []):
            if name.lower() != b"content-length":
                continue
            try:
                length = int(value)
            except ValueError:
                length = -1
            if length < 0 or length > self.max_body_bytes:
                message = "无效的 Content-Length" if length < 0 else detail
                response = JSONResponse(
                    {"detail": message, "code": "UPLOAD_BODY_LIMIT", "message": message},
                    status_code=400 if length < 0 else 413,
                )
                await response(scope, receive, send)
                return
        received = 0

        # 累计已读取的请求体大小，超限时终止后续读取。
        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    raise HTTPException(status_code=413, detail=detail)
            return message

        await self.app(scope, limited_receive, send)
