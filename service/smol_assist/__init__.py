"""smol-assist: GNSS assistance data for Smol Clocks and u-blox NTP servers.

This package holds the data acquisition (``acquire``, run by a systemd timer)
and the web service (``app``, run by Gunicorn). The two share the dataset
definitions in ``datasets`` and the state file in ``state``, and nothing else:
the web service never reads the fetcher's configuration, which holds the
Earthdata token.
"""

SOFTWARE_VERSION = "0.1.0-dev"
