"""The failure lab: break the service on purpose and measure what happens next.

    scenarios.py   the five failures: how each is caused, which alert must fire, what recovery means
    runner.py      runs one drill from a clean start and writes down the timeline
    load.py        steady traffic, and the customer's view of every request
    record.py      the run record on disk and the bundle the incident page reads
    migration.py   a migration that holds the write lock (the cause of one of the failures)
"""
