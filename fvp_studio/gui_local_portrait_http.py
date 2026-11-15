"""Local PNG request adapter, sharing the existing bounded GUI worker gate."""
import json
from urllib.parse import urlsplit

from .gui_local_portrait import prepare_request
from .gui_runtime import API_ROOT, GuiRuntimeError
from .local_portrait_codec import MAX_PNG_BYTES, PortraitConversionError


def handle_post(handler):
    url = urlsplit(handler.path)
    routes = {API_ROOT+"portrait-import": ("portrait-import/1", MAX_PNG_BYTES, "application/octet-stream"),
              API_ROOT+"portrait-local-prepare": ("portrait-local-prepare/1", 512*1024, "application/json")}
    if url.path not in routes:
        return False
    acquired = False
    try:
        handler._local_request()
        marker, maximum, mime = routes[url.path]
        if url.query or len(handler.path) > 4096 or handler.headers.get("X-FVP-GUI-Request") != marker:
            raise GuiRuntimeError("request_rejected", "请通过本地立绘导入操作提交。", 403)
        if handler.headers.get("Content-Type", "").split(";", 1)[0].strip() != mime:
            raise GuiRuntimeError("media_type_rejected", "本地立绘请求内容类型不正确。", 415)
        lengths = handler.headers.get_all("Content-Length", [])
        if handler.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
            raise GuiRuntimeError("invalid_request", "本地立绘请求长度不明确。")
        size = int(lengths[0])
        if not 0 < size <= maximum:
            raise GuiRuntimeError("request_too_large", "本地立绘请求超过大小限制。", 413)
        acquired = handler.server.heavy_requests.acquire(timeout=0.1)
        if not acquired:
            raise GuiRuntimeError("busy", "正在处理素材，请稍后再试。", 503)
        handler.connection.settimeout(30)
        payload = handler.rfile.read(size)
        if len(payload) != size:
            raise GuiRuntimeError("local_portrait_incomplete", "PNG 上传不完整，请重新准备。")
        if marker == "portrait-import/1":
            result = handler.server.runtime.local_portraits.import_bytes(payload)
        else:
            def invalid_constant(value):
                raise ValueError("不接受非有限 JSON 数值：" + value)
            request = json.loads(payload.decode("utf-8"), parse_constant=invalid_constant)
            result = prepare_request(handler.server.runtime, request)
        handler._json(result, 201)
    except GuiRuntimeError as exc:
        handler._error(exc)
    except PortraitConversionError as exc:
        handler._error(GuiRuntimeError(exc.code, str(exc), 422))
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as exc:
        handler._error(GuiRuntimeError("invalid_local_portrait", str(exc)[:300], 422))
    except (BrokenPipeError, ConnectionResetError):
        pass
    except (OSError, TimeoutError):
        handler._error(GuiRuntimeError("local_portrait_unavailable", "本地立绘库暂不可用，请保留工程后重试。", 503))
    finally:
        if acquired:
            handler.server.heavy_requests.release()
    return True
