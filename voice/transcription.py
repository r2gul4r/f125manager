from concurrent.futures import ThreadPoolExecutor
from time import perf_counter


class TurnTranscription:
    """Speculate on a pause, but only release text for the final voiced endpoint."""

    def __init__(self, transcribe):
        self.transcribe = transcribe
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.end = None

    def _decode(self, audio):
        start = perf_counter()
        text = self.transcribe(audio)
        return text, round((perf_counter() - start) * 1000)

    def preview(self, audio, end):
        if self.end != end and (self.future is None or self.future.done()):
            self.future = self.executor.submit(self._decode, audio)
            self.end = end

    def finish(self, audio, end):
        if self.future is None or self.end != end:
            self.future = self.executor.submit(self._decode, audio)
        return self.future.result()

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
