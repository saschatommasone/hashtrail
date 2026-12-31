"""The desktop GUI, built with PyQt6.

Install it with `pip install -e '.[gui]'` and start it with `hashtrail gui` or `hashtrail-gui`.

    app.py              starts the application
    main_window.py      the window: navigation, pages, menus, activity log, choice of catalog
    pages/              one module per page: roots, duplicates, similar folders, compare folders,
                        backup check, clean up, find a file, history, logs, import. search_page.py is what the
                        pages share that search the catalog again whenever a filter is changed.
                        file_search_tab.py is a part of the page for finding files.
    session.py          what the pages share: the catalog file and background jobs
    jobs.py             runs scans, imports and big queries in a background thread
    scan_runner.py      runs one or more scans, shows their progress and reports the result
    automatic_scans.py  scans the roots that are due, according to their schedules
    automatic_scans_bar.py  the line about that below the roots, with the switch for the closed window
    automatic_backups.py  makes a backup of the catalog and the log when it is time for one
    backups_dialog.py   the dialog about these backups
    copy_dialog.py      the dialog about what has to be copied before a folder can go
    requests.py         asking an open window to do something, e.g. from the menu of the Finder
    structure_view.py   the picture of two folders on the page "Compare folders"
    widgets.py          building blocks of the pages (choices, cards, progress)
    tables.py           lists that can be sorted, with menus for their rows
    dialogs.py          message boxes and dialogs used by several pages
    new_root_dialog.py  the dialog for adding a folder: checks its name while it is typed
    root_dialogs.py     dialogs about roots: skipped names, unreadable files
    log_view.py         the activity log: shows new log events below every page
    desktop.py          "Show in Finder" and the like
    style.py            colors and the style sheet

The GUI calls the same functions as the command line; it has no scanning or catalog
logic of its own.
"""
