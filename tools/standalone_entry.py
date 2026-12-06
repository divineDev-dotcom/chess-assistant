"""Frozen-app entry point for Chess Assistant."""

from chess_assistant.startup_errors import install_global_exception_handlers, report_exception

install_global_exception_handlers()

try:
    from chess_assistant.application import main
except BaseException as exc:
    report_exception(type(exc), exc, exc.__traceback__, context="Chess Assistant could not load its startup modules")
    raise

if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        if exc.code not in (None, 0):
            report_exception(type(exc), exc, exc.__traceback__, context="Chess Assistant exited during startup")
        raise
