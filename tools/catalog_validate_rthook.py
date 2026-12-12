"""Headless workers/validator before PyInstaller's Qt relocation hooks."""
import sys
if len(sys.argv)>1 and sys.argv[1]=='--multiprocessing-fork':
    # Windows frozen spawn must dispatch before the standard Qt hook imports
    # QtCore. All process targets are headless; the foreground path is unchanged.
    import multiprocessing
    from worker_diagnostics import ensure_stderr
    ensure_stderr()
    try:
        multiprocessing.freeze_support()
    except (OSError, EOFError) as exc:
        # The parent can die between CreateProcess and unpickling the IPC
        # handles. No user job has started at this point.
        from worker_diagnostics import interrupted_spawn
        if not interrupted_spawn(exc):
            raise
        sys.stderr.write(f'Owner exited during worker startup ({type(exc).__name__}, '
                         f'winerror={getattr(exc, "winerror", None)})\n')
        raise SystemExit(1) from None
if '--catalog-validate' in sys.argv:
    from catalog_sync_validation import cli
    raise SystemExit(cli(sys.argv[sys.argv.index('--catalog-validate')+1:]))
