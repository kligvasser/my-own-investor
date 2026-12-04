"""The weekly routine: what runs on its own between two sittings.

- ``sitting``  builds the weekly report once the broker is logged in, then says so.
- ``trade``    sends the orders the owner approved and armed, after the market opens.
- ``launchd``  installs the macOS jobs that run both, the daily collection and the
  dashboard.
"""
