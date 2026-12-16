"""Scenario 2: a spike after a launch post, 0 -> 50 users in 60 s.

Each user sends one request per second (as SteadyUser), so this is
0 -> 50 req/s in a minute, then a hold, then the run stops:

    locust -f loadtest/spike.py --headless --host http://localhost:8000

Kept apart from locustfile.py because Locust applies a LoadTestShape it
finds to every run of that file.
"""

import os

from locust import LoadTestShape

import locustfile  # also registers the pass-criteria listeners

# Import the module, not the class: Locust runs every user class it finds in
# this file's namespace.

RAMP_S = 60
HOLD_S = int(os.environ.get("DK_LT_HOLD_S", "240"))  # set low for a quick check
PEAK_USERS = int(os.environ.get("DK_LT_PEAK_USERS", "50"))


class SpikeUser(locustfile.SteadyUser):
    """SteadyUser's traffic mix, driven by SpikeShape."""


class SpikeShape(LoadTestShape):
    def tick(self):
        t = self.get_run_time()
        if t < RAMP_S:
            users = max(1, int(PEAK_USERS * t / RAMP_S))
            return users, PEAK_USERS  # spawn fast enough to follow the ramp
        if t < RAMP_S + HOLD_S:
            return PEAK_USERS, PEAK_USERS
        return None
