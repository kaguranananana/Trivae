"""检索分段耗时，只用于内部诊断。"""

from time import perf_counter


class RetrievalTimer:
    """每次搜索独立计时，连续两次标记之间为该阶段的墙钟耗时。"""

    def __init__(self) -> None:
        self.started = self.previous = perf_counter()
        self.stages: dict[str, float] = {}

    def mark(self, name: str) -> None:
        now = perf_counter()
        self.stages[name] = (now - self.previous) * 1000
        self.previous = now

    def elapsed_ms(self) -> float:
        return (perf_counter() - self.started) * 1000
