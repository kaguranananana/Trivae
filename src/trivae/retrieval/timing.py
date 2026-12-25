from time import perf_counter


class RetrievalTimer:
    def __init__(self) -> None:
        self.started = self.previous = perf_counter()
        self.stages: dict[str, float] = {}

    def mark(self, name: str) -> None:
        now = perf_counter()
        self.stages[name] = (now - self.previous) * 1000
        self.previous = now

    def elapsed_ms(self) -> float:
        return (perf_counter() - self.started) * 1000
