"""In-memory limits. Enough for one process on one host; resets on restart."""
import ipaddress
import time
from collections import defaultdict, deque


class RateLimit:
    def __init__(self, *rules, clock=time.monotonic):
        self.rules, self.clock = rules, clock   # rules: (max hits, seconds)
        self.window = max(seconds for _, seconds in rules)
        self.hits = defaultdict(deque)

    def allow(self, key):
        now = self.clock()
        if len(self.hits) > 10_000:
            for old in [k for k, h in self.hits.items() if h[-1] <= now - self.window]:
                del self.hits[old]
        hits = self.hits[key]
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if any(sum(t > now - seconds for t in hits) >= most for most, seconds in self.rules):
            return False
        hits.append(now)
        return True


def client_key(host):
    """One IPv6 customer usually controls a whole /64, so limit by that."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)
