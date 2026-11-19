"""Offline probe. No credentials, sockets, endpoint switching or external orders."""

from app.brokers.port import LimitWithStop


class FakeBroker:
    def __init__(self, *, lose_ack: bool = False) -> None:
        self.calls: list[LimitWithStop] = []
        self.lose_ack = lose_ack

    def submit_order(self, order: LimitWithStop) -> str:
        self.calls.append(order)
        if self.lose_ack:
            raise TimeoutError("offline lost acknowledgment")
        return f"offline:{order.leg_id}"
