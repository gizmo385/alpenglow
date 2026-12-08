"""Proving stacks: quick, throwaway trials of a service at
``https://<name>.proving.acbc.house``, started from a compose file.

``spec`` reads a compose file and decides what it may run, ``runner`` runs
it on the main Docker daemon, building every container's settings itself,
and ``__main__`` is the ``proving`` command. The proving broker
(``brokers/proving.py``) gives agents the same runner. See
``proving/README.md`` at the top of the repo.
"""
