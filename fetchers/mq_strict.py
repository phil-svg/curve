"""mq_strict — Rpc.mq for reads that must be complete.

Rpc.mq answers None for a call that reverted, and also for every call of a
chunk the RPC dropped (it bisects the chunk and gives up call by call). The
two cannot be told apart afterwards, so a provider hiccup can pass for "this
contract has no such function" or "this market has no loans". Here each chunk
ends on a call that always answers; a chunk without that answer raises.
"""
from fetch_markets import MULTICALL3, MQ_CHUNK

STAMP = (MULTICALL3, "getCurrentBlockTimestamp()", None)


def mq_strict(rpc, calls: list, block: str = "latest") -> list:
    out: list = []
    for i in range(0, len(calls), MQ_CHUNK - 1):
        r = rpc.mq(calls[i:i + MQ_CHUNK - 1] + [STAMP], block=block)
        if r[-1] is None:
            raise RuntimeError("multicall dropped by the RPC")
        out += r[:-1]
    return out
