class KsError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")

    def envelope(self) -> dict:
        err: dict = {"code": self.code}
        if self.detail:
            err["detail"] = self.detail
        return {"ok": False, "error": err}
