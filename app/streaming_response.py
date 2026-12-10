import logging
import sys
from threading import Lock

from anyio import CancelScope, get_cancelled_exc_class
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)


class ClosingIterator:
    """Serialize close with a worker's next(); disconnect cannot release admission early."""

    def __init__(self, stream, on_close=None):
        self.stream = iter(stream)
        self.on_close = on_close
        self.lock = Lock()
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        with self.lock:
            if self.closed:
                raise StopIteration
            return next(self.stream)

    def close(self, status='CANCELLED'):
        with self.lock:
            if self.closed:
                return
            self.stream.close()
            self.closed = True
            # Also runs for a generator which was never advanced.
            if self.on_close is not None:
                self.on_close(status)


class ClosingStreamingResponse(StreamingResponse):
    """响应结束时，关闭传入的同步事件生成器。"""

    def __init__(self, event_stream, *, on_close=None, **kwargs):
        self.event_stream = ClosingIterator(event_stream, on_close)
        super().__init__(self.event_stream, **kwargs)

    async def __call__(self, scope, receive, send):
        status = 'CANCELLED'
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            if not isinstance(exc, (get_cancelled_exc_class(), OSError)):
                status = 'FAILED'
            raise
        finally:
            handling_error = sys.exc_info()[0] is not None
            with CancelScope(shield=True):
                try:
                    await run_in_threadpool(self.event_stream.close, status)
                except Exception:
                    if not handling_error:
                        raise
                    logger.exception('关闭响应流时出错')
