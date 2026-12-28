"""libmpv 最小 ctypes 绑定：核心控制 + OpenGL 渲染 API。"""

import ctypes
import ctypes.util
import threading

# libmpv 要求客户端先把 LC_NUMERIC 设为 C，否则 mpv_create 返回 NULL
ctypes.CDLL(None).setlocale(1, b"C")

_lib = ctypes.CDLL(ctypes.util.find_library("mpv") or "libmpv.so.2")

# mpv_format
MPV_FORMAT_STRING = 1
MPV_FORMAT_FLAG = 3
MPV_FORMAT_INT64 = 4
MPV_FORMAT_DOUBLE = 5

# mpv_render_param_type
MPV_RENDER_PARAM_INVALID = 0
MPV_RENDER_PARAM_API_TYPE = 1
MPV_RENDER_PARAM_OPENGL_INIT_PARAMS = 2
MPV_RENDER_PARAM_OPENGL_FBO = 3
MPV_RENDER_PARAM_FLIP_Y = 4
MPV_RENDER_PARAM_ADVANCED_CONTROL = 10

MPV_RENDER_UPDATE_FRAME = 1


class mpv_render_param(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("data", ctypes.c_void_p)]


class mpv_opengl_init_params(ctypes.Structure):
    _fields_ = [
        ("get_proc_address", ctypes.c_void_p),
        ("get_proc_address_ctx", ctypes.c_void_p),
        ("extra_exts", ctypes.c_void_p),
    ]


class mpv_opengl_fbo(ctypes.Structure):
    _fields_ = [("fbo", ctypes.c_int), ("w", ctypes.c_int), ("h", ctypes.c_int), ("internal_format", ctypes.c_int)]


GET_PROC_ADDR_FN = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)
UPDATE_CB_FN = ctypes.CFUNCTYPE(None, ctypes.c_void_p)

_lib.mpv_create.restype = ctypes.c_void_p
_lib.mpv_initialize.argtypes = [ctypes.c_void_p]
_lib.mpv_set_option_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
_lib.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
_lib.mpv_get_property.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
_lib.mpv_set_property.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
_lib.mpv_free.argtypes = [ctypes.c_void_p]
_lib.mpv_render_context_create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(mpv_render_param)]
_lib.mpv_render_context_render.argtypes = [ctypes.c_void_p, ctypes.POINTER(mpv_render_param)]
_lib.mpv_render_context_update.argtypes = [ctypes.c_void_p]
_lib.mpv_render_context_update.restype = ctypes.c_uint64
_lib.mpv_render_context_set_update_callback.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
_lib.mpv_render_context_free.argtypes = [ctypes.c_void_p]
_lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]


def _b(s):
    if isinstance(s, str):
        return s.encode()
    if isinstance(s, (int, float)):
        return str(s).encode()
    return s


class MpvCore:
    def __init__(self, options=None):
        # Qt 等框架可能重置 locale，必须在 mpv_create 前再设一次
        ctypes.CDLL(None).setlocale(1, b"C")
        self._lock = threading.RLock()
        self.handle = _lib.mpv_create()
        self._render_lock = threading.Lock()
        if not self.handle:
            raise RuntimeError("mpv_create 失败")
        base = {
            "vo": "libmpv",
            "idle": "yes",
            "terminal": "no",
            "input-default-bindings": "no",
            "osc": "no",
            "sub-auto": "no",
            "sid": "no",
            "keep-open": "always",
            "cache": "yes",
            "demuxer-max-bytes": "200MiB",
            "cache-secs": "60",
            "demuxer-readahead-secs": "60",
            "hwdec": "auto",
            "sub-font": "Noto Sans CJK SC",
            "sub-font-size": "44",
            "sub-pos": "92",
            "sub-border-size": "2",
            "sub-shadow-offset": "1",
        }
        base.update(options or {})
        for k, v in base.items():
            _lib.mpv_set_option_string(self.handle, _b(k), _b(str(v)))
        if _lib.mpv_initialize(self.handle) < 0:
            raise RuntimeError("mpv_initialize 失败")
        self._render_ctx = ctypes.c_void_p()
        self._cb_refs = []

    def command(self, *args):
        encoded = [_b(a) for a in args]
        arr = (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)
        with self._lock:
            return _lib.mpv_command(self.handle, arr)

    def get(self, name, fmt=MPV_FORMAT_STRING):
        with self._lock:
            return self._get(name, fmt)

    def _get(self, name, fmt):
        if fmt == MPV_FORMAT_STRING:
            out = ctypes.c_void_p()
            if _lib.mpv_get_property(self.handle, _b(name), fmt, ctypes.byref(out)) < 0 or not out.value:
                return None
            s = ctypes.string_at(out.value).decode()
            _lib.mpv_free(out)
            return s
        if fmt == MPV_FORMAT_DOUBLE:
            out = ctypes.c_double()
        elif fmt == MPV_FORMAT_FLAG:
            out = ctypes.c_int()
        else:
            out = ctypes.c_int64()
        if _lib.mpv_get_property(self.handle, _b(name), fmt, ctypes.byref(out)) < 0:
            return None
        return out.value

    def set(self, name, value, fmt=MPV_FORMAT_FLAG):
        with self._lock:
            return self._set(name, value, fmt)

    def _set(self, name, value, fmt):
        if fmt == MPV_FORMAT_FLAG:
            data = ctypes.c_int(int(bool(value)))
        elif fmt == MPV_FORMAT_DOUBLE:
            data = ctypes.c_double(value)
        elif fmt == MPV_FORMAT_INT64:
            data = ctypes.c_int64(value)
        else:
            data = ctypes.c_char_p(_b(value))
            return _lib.mpv_set_property(self.handle, _b(name), fmt, data)
        return _lib.mpv_set_property(self.handle, _b(name), fmt, ctypes.byref(data))

    def create_render_context(self, get_proc_address):
        cb = GET_PROC_ADDR_FN(get_proc_address)
        self._cb_refs.append(cb)
        init = mpv_opengl_init_params(ctypes.cast(cb, ctypes.c_void_p), None, None)
        api = ctypes.c_char_p(b"opengl")
        params = (mpv_render_param * 3)(
            mpv_render_param(MPV_RENDER_PARAM_API_TYPE, ctypes.cast(api, ctypes.c_void_p)),
            mpv_render_param(MPV_RENDER_PARAM_OPENGL_INIT_PARAMS, ctypes.cast(ctypes.byref(init), ctypes.c_void_p)),
            mpv_render_param(MPV_RENDER_PARAM_INVALID, None),
        )
        if _lib.mpv_render_context_create(ctypes.byref(self._render_ctx), self.handle, params) < 0:
            raise RuntimeError("mpv_render_context_create 失败")

    def set_update_callback(self, fn):
        cb = UPDATE_CB_FN(fn)
        self._cb_refs.append(cb)
        _lib.mpv_render_context_set_update_callback(self._render_ctx, ctypes.cast(cb, ctypes.c_void_p), None)

    def render(self, fbo, w, h):
        # 渲染只在 Qt 主线程调用；用独立渲染锁而非大锁，避免字幕/查询调用排在 render 阻塞等待后面
        with self._render_lock:
            return self._render(fbo, w, h)

    def _render(self, fbo, w, h):
        gl_fbo = mpv_opengl_fbo(fbo, w, h, 0)
        flip = ctypes.c_int(1)
        params = (mpv_render_param * 3)(
            mpv_render_param(MPV_RENDER_PARAM_OPENGL_FBO, ctypes.cast(ctypes.byref(gl_fbo), ctypes.c_void_p)),
            mpv_render_param(MPV_RENDER_PARAM_FLIP_Y, ctypes.cast(ctypes.byref(flip), ctypes.c_void_p)),
            mpv_render_param(MPV_RENDER_PARAM_INVALID, None),
        )
        _lib.mpv_render_context_render(self._render_ctx, params)
        return True

    def destroy_render(self):
        if self._render_ctx:
            _lib.mpv_render_context_set_update_callback(self._render_ctx, None, None)
            _lib.mpv_render_context_free(self._render_ctx)
            self._render_ctx = ctypes.c_void_p()

    def destroy(self):
        self.destroy_render()
        if self.handle:
            _lib.mpv_terminate_destroy(self.handle)
            self.handle = None